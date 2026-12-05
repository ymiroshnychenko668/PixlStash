"""Serve the stock workflow and model catalog within the caller's publication scope."""

from collections import Counter, defaultdict
from contextlib import contextmanager
import json
from pathlib import PurePosixPath
import re
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from pixlstash.corvus.editor import editor_sources
from pixlstash.corvus.identity import require_catalog_edit
from pixlstash.corvus.inventory_fields import (
    can_edit,
    read_fields,
    write_fields,
    saved_favourites,
    change_favourites,
)
from pixlstash.routes.favourites import FavouritesRequest
from pixlstash.corvus.gallery import _SETS, _VISIBLE, _scope, _set
from pixlstash.corvus.workflow_prompt import (
    graph_json,
    graph_ref,
    picture_prompt,
    portable_prompt,
    publication_context,
)
from pixlstash.hub.workflow_cards import CORE_RULE_VERSION, variant_workflow_id
from pixlstash.routes.model_shelf import (
    ADAPTER_BLOCK_FILE_KINDS,
    CURATABLE_CAPABILITIES,
    FILE_KINDS,
    ModelEditRequest,
    ModelsHiddenRequest,
    ModelResponse,
)
from pixlstash.routes.workflows import (
    MAX_SAMPLE_PICTURES,
    WorkflowCard,
    WorkflowCardEdit,
    WorkflowCardDetail,
)
from pixlstash.services.workflow_card_service import COVER_DEPTH, ONE_OFF_PICTURES
from pixlstash.services.workflow_hash import (
    SHA256_FIELD_RE,
    drop_widgets,
    graph_key,
    reduce_api_graph,
)
from pixlstash.services.workflow_identity import WORKFLOW_KEY_VERSION
from pixlstash.trusted_sqlite import TrustedSQLiteLocationError, checked_read_connection
from pixlstash.utils.known_base_models import completions, fold


def selected_set(request: Request):
    ids = request.query_params.getlist("set_id")
    if not ids:
        return None
    if len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", ids[0]):
        raise HTTPException(404, "Collection not found")
    value = int(ids[0])
    if value > 2**63 - 1:
        raise HTTPException(404, "Collection not found")
    return value


@contextmanager
def _hub(path):
    try:
        with checked_read_connection(str(path), require_trusted_owner=True) as conn:
            conn.row_factory = sqlite3.Row
            yield conn
    except (TrustedSQLiteLocationError, sqlite3.Error):
        raise HTTPException(503, "PixlStash hub is unavailable") from None


def _visible(vault, access, set_id, *, models=False):
    params = _scope(access, set_id=set_id)

    def read(session):
        conn = session.connection()
        conn.exec_driver_sql("BEGIN")
        if set_id is not None:
            _set(conn, params)
        rows = (
            conn.exec_driver_sql(
                f"""WITH visible AS ({_VISIBLE})
                SELECT v.id, v.imported_at, v.asset_id, v.library_id, v.attributes, v.format, v.file_path,
                       p.run_workflow_version AS run_version,
                       p.workflow_structural_hash AS recipe, p.run_workflow_id AS workflow
                FROM visible v JOIN picture p ON p.id=v.id
                ORDER BY v.imported_at DESC, v.id DESC""",
                params,
            )
            .mappings()
            .all()
        )
        attached = defaultdict(set)
        if models:
            # Only explicit assignments to an authorized set in THIS selection.
            # A character attachment or a different user's set cannot grant a read.
            for digest, library in conn.exec_driver_sql(
                f"""WITH visible AS ({_VISIBLE}), sets AS ({_SETS})
                    SELECT DISTINCT a.adapter_sha256, s.libraryId FROM adapter_attachment a
                    JOIN sets s ON a.entity_type='set' AND s.id=a.entity_id
                    JOIN picturesetmember m ON m.set_id=s.id
                    JOIN visible v ON v.id=m.picture_id AND v.library_id=s.libraryId
                    WHERE :set_id IS NULL OR s.id=:set_id""",
                params,
            ):
                attached[digest].add(library)
        return rows, attached

    return vault.db.run_immediate_read_task(read)


def _basename(name):
    return PurePosixPath((name or "").replace("\\", "/")).name


def _recorded(hub, pictures):
    hashes = {p["recipe"] for p in pictures if p["recipe"]}
    manual_ids = {p["workflow"] for p in pictures if p["workflow"]}
    manual = {
        r[0]
        for r in hub.execute(
            """SELECT workflow_id FROM workflow_document
           WHERE workflow_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(manual_ids)),),
        )
    }
    recipes = {}
    for r in hub.execute(
        """SELECT r.structural_hash, r.topology_hash, r.node_count, c.workflow_type,
                  c.core_hash, f.families, m.workflow_id, k.workflow_id AS kept
           FROM workflow_recipe r
           JOIN workflow_variant v ON v.structural_hash=r.structural_hash AND v.key_version=?
           JOIN workflow_topology_core c ON c.topology_hash=v.topology_hash AND c.core_version=?
           LEFT JOIN workflow_group_member m ON m.topology_hash=v.topology_hash
           LEFT JOIN workflow_variant_family f ON f.structural_hash=r.structural_hash
           LEFT JOIN workflow_kept_variant k ON k.structural_hash=r.structural_hash
           WHERE r.structural_hash IN (SELECT value FROM json_each(?))""",
        (WORKFLOW_KEY_VERSION, CORE_RULE_VERSION, json.dumps(sorted(hashes))),
    ):
        workflow = r["workflow_id"]
        if not workflow and r["families"] is not None:
            workflow = variant_workflow_id(r["kept"], r["core_hash"], r["families"])
        if workflow:
            recipes[r["structural_hash"]] = (workflow, r)
    grouped = defaultdict(list)
    for p in pictures:
        mapped = recipes.get(p["recipe"])
        workflow_id, recipe = mapped or (None, None)
        if p["workflow"] in manual:
            workflow_id = p["workflow"]
        if workflow_id:
            grouped[workflow_id].append((p, recipe))
    details = {}
    for key, members in grouped.items():
        variants = {}
        for p, recipe in members:
            if recipe is None:
                continue
            h = recipe["structural_hash"]
            if h not in variants:
                variants[h] = {
                    "structural_hash": h,
                    "node_count": recipe["node_count"],
                    "first_seen_at": p["imported_at"],
                    "last_used": p["imported_at"],
                    "pictures": 0,
                }
            variants[h]["pictures"] += 1
            variants[h]["first_seen_at"] = p["imported_at"]
        covers = [
            {"picture_id": p["id"], "url": f"/pictures/thumbnails/{p['id']}.webp"}
            for p, _ in members[:COVER_DEPTH]
        ]
        topologies = sorted({r["topology_hash"] for _, r in members if r})
        # Hub-wide owner edits (names, notes, pins, covers, ratings and graph
        # defaults) have no per-subject grant. A neutral name identifies this card.
        card = WorkflowCard(
            id=key,
            name=f"Workflow {key.split(':')[-1][:12]}",
            type=next((r["workflow_type"] for _, r in members if r), None),
            manual=key in manual,
            imported=key in manual,
            covers=covers,
            picture_count=len(members),
            variant_count=len(variants),
            topologies=topologies,
            last_used=members[0][0]["imported_at"],
            created_at=members[-1][0]["imported_at"],
        )
        details[key] = WorkflowCardDetail(
            card=card, variants=list(variants.values())
        ).model_dump()
    return details, {
        key: [picture["id"] for picture, _ in members]
        for key, members in grouped.items()
    }


def _graph_detail(key, name, graph):
    nodes = reduce_api_graph(graph)
    return WorkflowCardDetail(
        card=WorkflowCard(
            id=key,
            name=name,
            origin_category="comfyui",
            base_topology=graph_key(drop_widgets(nodes)),
        )
    ).model_dump()


def _attach_graph(detail, graph, source):
    card = detail["card"]
    card["editorSource"] = {
        "assetId": source["assetId"],
        "libraryId": source["libraryId"],
        "pictureId": source["pictureId"],
        "workflowId": card["id"],
        "graphRef": graph_ref(graph),
    }
    detail["editorNodeTypes"] = sorted({node["class_type"] for node in graph.values()})


def _shelf(hub, pictures, attachments):
    counts = Counter(p["recipe"] for p in pictures if p["recipe"])
    verified = defaultdict(set)
    for row in hub.execute(
        """SELECT structural_hash, widget_name, normalized_filename FROM workflow_recipe_asset
           WHERE structural_hash IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(counts)),),
    ):
        digest = row["normalized_filename"]
        if SHA256_FIELD_RE.search(row["widget_name"]) and re.fullmatch(
            "[0-9a-f]{64}", digest
        ):
            verified[digest].add(row["structural_hash"])
    digests = json.dumps(sorted(verified.keys() | attachments))
    recipe_libraries = defaultdict(set)
    for picture in pictures:
        recipe_libraries[picture["recipe"]].add(picture["library_id"])
    libraries = {}
    models = []
    for row in hub.execute(
        """SELECT id, sha256, filename, kind, file_kind, file_size, provenance, param_count
           FROM model WHERE sha256 IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (digests,),
    ):
        digest = row["sha256"]
        libraries[digest] = set(attachments.get(digest, ()))
        for recipe in verified[digest]:
            libraries[digest].update(recipe_libraries[recipe])
        name = _basename(row["filename"])
        models.append(
            ModelResponse(
                **{
                    **dict(row),
                    "filename": name,
                    "display_name": name,
                    "pictures_verified": sum(
                        counts[r] for r in verified[row["sha256"]]
                    ),
                }
            ).model_dump()
        )
    return models, libraries


def make_native_workspace_router(vault, authorize, hub_path, editor_workflow=None):
    router = APIRouter()

    def workflow_details(
        request, access, set_id, workflow_id=None, expected_ref=None, managed=None
    ):
        pictures, _ = _visible(vault, access, set_id)
        by_asset = {p["asset_id"]: p for p in pictures}
        owners = {p["id"]: p["library_id"] for p in pictures}
        requested = request.query_params.get("assetId")
        graphs = {}
        with _hub(hub_path) as hub:
            details, member_ids = _recorded(hub, pictures)
            if workflow_id in (None, "worker:source-frame") and editor_workflow:
                info = managed or editor_workflow(request, access, set_id)
                source = by_asset.get(info["assetId"]) if info else None
                if (
                    source
                    and (source["id"], source["library_id"])
                    == (info["pictureId"], info["libraryId"])
                    and requested in (None, info["assetId"])
                ):
                    graph = portable_prompt(info["graph"])
                    if graph:
                        key = "worker:source-frame"
                        detail = _graph_detail(key, info["name"], graph)
                        _attach_graph(detail, graph, info)
                        details[key], graphs[key] = detail, graph
            if workflow_id == "worker:source-frame":
                return details, member_ids, graphs, owners
            recorded = {pid: key for key, ids in member_ids.items() for pid in ids}
            variants = defaultdict(dict)
            wanted_base = workflow_id.partition("@")[0] if workflow_id else None
            contexts = {p["asset_id"]: publication_context(p) for p in pictures}
            for p in pictures:
                context = contexts[p["asset_id"]]
                if context is None:
                    continue
                parent, attempt = context
                source = by_asset.get(parent)
                source_context = contexts.get(parent)
                if (
                    not source_context
                    or attempt != source_context[1]
                    or source["library_id"] != p["library_id"]
                    or requested not in (None, parent)
                ):
                    continue
                base = recorded.get(p["id"])
                if (
                    wanted_base
                    and base != wanted_base
                    and (base or not wanted_base.startswith("embedded:"))
                ):
                    continue
                graph = picture_prompt(hub, vault.image_root, p)
                if graph is None:
                    continue
                ref = graph_ref(graph)
                base = base or "embedded:" + ref
                if wanted_base not in (None, base):
                    continue
                group = variants[base].setdefault(ref, (graph, source, []))
                group[2].append(p["id"])
            for base, entries in variants.items():
                # Stock groups can contain several pinned parameter sets with
                # identical topology. Keep a reproducible card per exact graph.
                represented = {pid for _, _, ids in entries.values() for pid in ids}
                has_other_members = (
                    base in member_ids and set(member_ids[base]) != represented
                )
                separate_cards = has_other_members or len(entries) > 1
                for ref, (graph, source, ids) in entries.items():
                    key = base
                    if separate_cards or workflow_id == base + "@" + ref:
                        key = base + "@" + ref
                    if workflow_id not in (None, key) or expected_ref not in (
                        None,
                        ref,
                    ):
                        continue
                    if key not in details:
                        name = " → ".join(
                            dict.fromkeys(node["class_type"] for node in graph.values())
                        )
                        if len(entries) > 1:
                            name += " · " + ref[:8]
                        detail = _graph_detail(key, name, graph)
                        detail["card"]["picture_count"] = len(ids)
                        detail["card"]["covers"] = [
                            {"picture_id": i, "url": f"/pictures/thumbnails/{i}.webp"}
                            for i in ids[:COVER_DEPTH]
                        ]
                        details[key], member_ids[key] = detail, ids
                    _attach_graph(
                        details[key],
                        graph,
                        {
                            "assetId": source["asset_id"],
                            "pictureId": source["id"],
                            "libraryId": source["library_id"],
                        },
                    )
                    graphs[key] = graph
                if len(entries) > 1 and workflow_id is None and not has_other_members:
                    # Every member is represented on its own exact card.
                    details.pop(base, None)
        return details, member_ids, graphs, owners

    def catalog_workflows(request, access, set_id, workflow_id=None):
        details, members, _, owners = workflow_details(
            request, access, set_id, workflow_id
        )
        libraries = {
            key: {owners[picture] for picture in members.get(key, ())}
            for key in details
        }
        annotations = read_fields(vault, "workflow", libraries)
        for key, detail in details.items():
            fields = annotations.get(key, {})
            card = detail["card"]
            card["notes"] = fields.get("notes")
            card["catalogEditable"] = can_edit(access, libraries[key])
            card["name"] = fields.get("name") or card["name"]
            detail["hidden"] = card["hidden"] = bool(fields.get("hidden"))
            detail["notes"] = fields.get("notes")
        return details, libraries

    @router.get("/workflows")
    def workflows(
        request: Request,
        set_id: int | None = Depends(selected_set),
        include_one_offs: bool = False,
        include_hidden: bool = False,
        access=Depends(authorize),
    ):
        details, _ = catalog_workflows(request, access, set_id)
        all_cards = [d["card"] for d in details.values()]
        one_offs = {
            c["id"]
            for c in all_cards
            if not c["imported"]
            and not c.get("editorSource")
            and c["picture_count"] < ONE_OFF_PICTURES
        }
        return {
            "cards": [
                c
                for c in all_cards
                if (include_one_offs or c["id"] not in one_offs)
                and (include_hidden or not c["hidden"])
            ],
            "editorSources": editor_sources(
                vault, access, set_id, asset_id=request.query_params.get("assetId")
            ),
            "one_offs": len(one_offs),
            "hidden": sum(c["hidden"] for c in all_cards),
        }

    @router.get("/workflows/{workflow_id}")
    def workflow(
        workflow_id: str,
        request: Request,
        set_id: int | None = Depends(selected_set),
        access=Depends(authorize),
    ):
        details, _ = catalog_workflows(request, access, set_id, workflow_id)
        if workflow_id not in details:
            raise HTTPException(404, "Workflow not found")
        return details[workflow_id]

    @router.patch("/workflows/{workflow_id}")
    def edit_workflow(
        workflow_id: str,
        request: Request,
        payload: WorkflowCardEdit,
        set_id: int | None = Depends(selected_set),
        access=Depends(authorize),
    ):
        require_catalog_edit(access)
        changes = payload.model_dump(exclude_unset=True)
        if not changes or changes.keys() - {"name", "notes", "hidden"}:
            raise HTTPException(400, "Expected workflow name, notes or hidden state")
        details, libraries = catalog_workflows(request, access, set_id, workflow_id)
        if workflow_id not in details:
            raise HTTPException(404, "Workflow not found")
        if not libraries[workflow_id]:
            raise HTTPException(409, "This workflow is supplied by the editor")
        write_fields(
            vault, access, "workflow", {workflow_id: libraries[workflow_id]}, changes
        )
        updated, _ = catalog_workflows(request, access, set_id, workflow_id)
        if workflow_id not in updated:
            raise HTTPException(404, "Workflow not found")
        return updated[workflow_id]

    @router.get("/workflows/{workflow_id}/pictures")
    def workflow_pictures(
        workflow_id: str,
        request: Request,
        set_id: int | None = Depends(selected_set),
        limit: int = Query(6, ge=1, le=MAX_SAMPLE_PICTURES),
        access=Depends(authorize),
    ):
        details, member_ids, _, _ = workflow_details(
            request, access, set_id, workflow_id
        )
        if workflow_id not in details:
            raise HTTPException(404, "Workflow not found")
        return member_ids.get(workflow_id, [])[:limit]

    @router.get("/workflows/{workflow_id}/editor-graph")
    def editor_graph(
        workflow_id: str,
        request: Request,
        set_id: int | None = Depends(selected_set),
        access=Depends(authorize),
    ):
        query = request.query_params
        for key in ("assetId", "workspaceLibraryId", "graphRef"):
            if len(query.getlist(key)) != 1 or not query[key]:
                raise HTTPException(404, "Workflow not found")
        ref = query["graphRef"]
        if not re.fullmatch("[a-f0-9]{64}", ref):
            raise HTTPException(404, "Workflow not found")
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401)
        # The browser can describe a source on a view-only token. Delivering
        # its prompt to an editor also requires the operator's current grant
        # for this exact image at the Worker.
        info = (
            editor_workflow(request, access, set_id, asset_id=query["assetId"])
            if editor_workflow
            else None
        )
        if (
            not info
            or info["assetId"] != query["assetId"]
            or info["libraryId"] != query["workspaceLibraryId"]
        ):
            raise HTTPException(404, "Workflow not found")
        details, _, graphs, _ = workflow_details(
            request, access, set_id, workflow_id, ref, managed=info
        )
        source = details.get(workflow_id, {}).get("card", {}).get("editorSource", {})
        if source.get("graphRef") != ref or any(
            source.get(k) != info[k] for k in ("assetId", "pictureId", "libraryId")
        ):
            raise HTTPException(404, "Workflow not found")
        return {
            "workflowId": workflow_id,
            "graphRef": ref,
            "assetId": source["assetId"],
            "libraryId": source["libraryId"],
            "graphJson": graph_json(graphs[workflow_id]),
        }

    def read_models(access, set_id):
        pictures, attachments = _visible(vault, access, set_id, models=True)
        with _hub(hub_path) as hub:
            models, libraries = _shelf(hub, pictures, attachments)
        fields = read_fields(vault, "model", libraries)
        for model in models:
            digest = model["sha256"]
            model["catalogEditable"] = model["file_kind"] != "engine" and can_edit(
                access, libraries[digest]
            )
            changes = fields.get(digest, {})
            model.update(changes)
            if "base_model" in changes:
                model["base_model_folded"] = model["base_model_canonical"] = fold(
                    model["base_model"]
                )
                model["base_model_source"] = "user"
        return models, libraries

    def model_selection(access, set_id, ids):
        models, libraries = read_models(access, set_id)
        selected = [model for model in models if model["id"] in ids]
        if len(selected) != len(ids):
            raise HTTPException(404, "Model not found")
        if any(model["file_kind"] == "engine" for model in selected):
            raise HTTPException(409, "Built-in engines cannot be edited")
        return selected, {
            model["sha256"]: libraries[model["sha256"]] for model in selected
        }

    @router.put("/models/hidden")
    def hide_models(
        payload: ModelsHiddenRequest,
        set_id: int | None = Depends(selected_set),
        access=Depends(authorize),
    ):
        require_catalog_edit(access)
        _, targets = model_selection(access, set_id, set(payload.ids))
        write_fields(vault, access, "model", targets, {"hidden": payload.hidden})
        models, _ = read_models(access, set_id)
        return {"hidden_models": sorted(m["id"] for m in models if m["hidden"])}

    def favourite_libraries(request, access, set_id, kind):
        if kind == "workflow":
            return catalog_workflows(request, access, set_id)[1]
        if kind == "model":
            return read_models(access, set_id)[1]
        raise HTTPException(400, "Expected model or workflow favourites")

    @router.get("/favourites")
    def favourites(
        request: Request,
        set_id: int | None = Depends(selected_set),
        access=Depends(authorize),
    ):
        saved = saved_favourites(vault, access)
        result = {"workflow": [], "model": [], "set": []}
        for kind in {row[0] for row in saved}:
            libraries = favourite_libraries(request, access, set_id, kind)
            result[kind] = sorted(
                {
                    key
                    for entity, key, library in saved
                    if entity == kind and library in libraries.get(key, ())
                }
            )
        return result

    @router.put("/favourites")
    def set_favourites(
        request: Request,
        payload: FavouritesRequest,
        set_id: int | None = Depends(selected_set),
        access=Depends(authorize),
    ):
        require_catalog_edit(access)
        libraries = favourite_libraries(request, access, set_id, payload.kind)
        change_favourites(
            vault, access, payload.kind, payload.keys, libraries, payload.favourite
        )
        return favourites(request, set_id, access)

    @router.patch("/models")
    def edit_models(
        payload: ModelEditRequest,
        set_id: int | None = Depends(selected_set),
        access=Depends(authorize),
    ):
        require_catalog_edit(access)
        changes = payload.model_dump(exclude_unset=True, exclude={"ids"})
        ids = set(payload.ids)
        if not changes or ("display_name" in changes and len(ids) != 1):
            raise HTTPException(
                400, "Choose fields to edit; rename one model at a time"
            )
        if "file_kind" in changes and changes["file_kind"] not in FILE_KINDS:
            raise HTTPException(400, "Invalid model file kind")
        if set(changes.get("capabilities") or ()) - set(CURATABLE_CAPABILITIES):
            raise HTTPException(400, "Invalid feature")
        if "trigger_words" in changes:
            changes["trigger_words"] = list(
                dict.fromkeys(
                    word.strip()
                    for word in changes["trigger_words"] or []
                    if word.strip()
                )
            )
        if "capabilities" in changes:
            changes["capabilities"] = list(dict.fromkeys(changes["capabilities"] or []))
        if "suggest_kind" in changes and changes["suggest_kind"] is None:
            raise HTTPException(400, "Expected a kind suggestion preference")
        selected, writes = model_selection(access, set_id, ids)
        for model in selected:
            if changes.get(
                "file_kind", model["file_kind"]
            ) == "adapter" and not changes.get("kind", model["kind"]):
                raise HTTPException(400, "Choose an adapter algorithm")
        sent = list(changes)
        if "file_kind" in changes or "suggest_kind" in changes:
            changes["kind_decided"] = not changes.pop("suggest_kind", False)
        write_fields(vault, access, "model", writes, changes)
        return {"updated": sorted(ids), "fields": sent}

    @router.get("/adapters")
    def adapters(
        set_id: int | None = Depends(selected_set),
        file_kind: str = "adapter",
        q: str = "",
        access=Depends(authorize),
    ):
        if file_kind not in ADAPTER_BLOCK_FILE_KINDS:
            raise HTTPException(400, "Unknown adapter file kind")
        return {
            "adapters": [
                m
                for m in read_models(access, set_id)[0]
                if m["file_kind"] == file_kind
                and any(
                    q.casefold() in (m[field] or "").casefold()
                    for field in ("filename", "display_name")
                )
            ]
        }

    @router.get("/checkpoints")
    def checkpoints(
        set_id: int | None = Depends(selected_set),
        q: str = "",
        access=Depends(authorize),
    ):
        rows, _ = read_models(access, set_id)
        return {
            "checkpoints": [
                m
                for m in rows
                if m["file_kind"] == "checkpoint"
                and any(
                    q.casefold() in (m[field] or "").casefold()
                    for field in ("filename", "display_name")
                )
            ]
        }

    @router.get("/models/base-models")
    def base_models(
        set_id: int | None = Depends(selected_set), access=Depends(authorize)
    ):
        if set_id is not None:
            _visible(vault, access, set_id)
        return {"base_models": completions()}

    @router.get("/model-folders")
    def folders(set_id: int | None = Depends(selected_set), access=Depends(authorize)):
        ids = [m["id"] for m in read_models(access, set_id)[0]]
        with _hub(hub_path) as hub:
            rows = hub.execute(
                """SELECT f.id, f.kind, COUNT(*) AS file_count, SUM(CASE WHEN mf.state='present' THEN COALESCE(m.file_size,0) ELSE 0 END) AS present_bytes
                   FROM model_folder f JOIN model_file mf ON mf.model_folder_id=f.id
                   JOIN model m ON m.id=mf.model_id WHERE m.id IN (SELECT value FROM json_each(?))
                   GROUP BY f.id ORDER BY f.id""",
                (json.dumps(ids),),
            )
            return {
                "folders": [
                    {**dict(r), "display_name": f"Model folder {r['id']}"} for r in rows
                ]
            }

    return router
