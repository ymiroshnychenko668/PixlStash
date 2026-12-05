"""The transferable CPU image prompt for a particular published picture."""

import hashlib
import json
from pathlib import Path
import re

from pixlstash.services.workflow_hash import structural_hash
from pixlstash.services.workflow_io import api_graph
from pixlstash.utils.comfyui_utilities import find_comfy_api_prompt
from pixlstash.utils.image_processing.image_utils import ImageUtils

_LOADER = "PixlStashPictureLoader"
_SAVER = "PixlStashPictureSaver"
_SINKS = {"PreviewImage", _SAVER}


def portable_prompt(raw):
    """Preserve node IDs and wires while discarding presentation-only metadata.

    The isolated editor mounts exactly one source at picture 1. Only a complete
    image chain from that loader to an allowed output can be handed to Worker.
    """
    if not isinstance(raw, dict) or not 2 <= len(raw) <= 256:
        return None
    graph, parents, outputs = {}, {}, []
    for key, node in raw.items():
        if not isinstance(key, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", key):
            return None
        if not isinstance(node, dict) or node.keys() - {
            "class_type",
            "inputs",
            "_meta",
        }:
            return None
        kind, inputs = node.get("class_type"), node.get("inputs")
        if not isinstance(kind, str) or not isinstance(inputs, dict):
            return None
        if kind == _LOADER:
            if (
                inputs.keys() - {"picture_ids", "library"}
                or inputs.get("picture_ids") != "1"
                or inputs.get("library", "") != ""
            ):
                return None
        elif kind in (_SAVER, "PreviewImage", "ImageInvert"):
            field = "image" if kind == "ImageInvert" else "images"
            allowed = {field}
            if kind == _SAVER:
                allowed.update(("filename_prefix", "save_workflow"))
                if (
                    inputs.get("filename_prefix") != "frame"
                    or type(inputs.get("save_workflow")) is not bool
                ):
                    return None
            link = inputs.get(field)
            if inputs.keys() - allowed or not isinstance(link, list) or len(link) != 2:
                return None
            upstream, slot = link
            if not isinstance(upstream, str) or type(slot) is not int or slot != 0:
                return None
            parents[key] = upstream
            if kind in _SINKS:
                outputs.append(key)
        else:
            return None
        graph[key] = {"class_type": kind, "inputs": dict(inputs)}
    reached = set()
    for output in outputs:
        path = {output}
        key = parents[output]
        while key not in reached:
            if key in path or key not in graph or graph[key]["class_type"] in _SINKS:
                return None
            path.add(key)
            if key not in parents:
                break
            key = parents[key]
        if key in outputs:
            return None
        reached.update(path)
    return graph if len(reached) == len(graph) else None


def graph_json(graph):
    return json.dumps(graph, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def graph_ref(graph):
    return hashlib.sha256(graph_json(graph).encode("utf-8")).hexdigest()


def publication_context(picture):
    """Read the publisher's authoritative origin, parent and attempt tuple."""
    attrs = {}
    for entry in json.loads(picture["attributes"]):
        key = entry["key"]
        if entry["source"] == "MediaWorker" and key in (
            "origin",
            "sourceAssetId",
            "attemptRef",
        ):
            if key in attrs or len(entry["values"]) != 1 or not entry["values"][0]:
                return None
            attrs[key] = entry["values"][0]
    parent = attrs.get("sourceAssetId")
    if (parent is not None) != (attrs.get("origin") == "comfyui-derived"):
        return None
    return parent or picture["asset_id"], attrs.get("attemptRef")


def picture_prompt(hub, image_root, picture):
    """Recover actual API nodes from the pinned run version or the published PNG.

    A reduced recipe and the latest (unpinned) hub document are not executable
    evidence for this picture. Do not substitute either for a missing version.
    """
    if picture["format"] == "PNG":
        directory = Path(image_root).resolve()
        path = (directory / picture["file_path"]).resolve()
        if not path.is_relative_to(directory / ".corvus" / "objects"):
            return None
        try:
            raw = find_comfy_api_prompt(ImageUtils.extract_embedded_metadata(str(path)))
        except (ValueError, RecursionError):
            return None
        if raw:
            graph = portable_prompt(raw)
            if graph and (
                not picture["recipe"] or structural_hash(graph) == picture["recipe"]
            ):
                return graph
            return None
    if picture["workflow"] and picture["run_version"] is not None:
        row = hub.execute(
            """SELECT document, api_document FROM workflow_version
               WHERE workflow_id=? AND version=?""",
            (picture["workflow"], picture["run_version"]),
        ).fetchone()
        if row:
            for data in row:
                if data:
                    try:
                        raw = api_graph(json.loads(data))
                    except (TypeError, ValueError, RecursionError):
                        continue
                    if raw:
                        return portable_prompt(raw)
    return None
