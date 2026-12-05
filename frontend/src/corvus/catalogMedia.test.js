import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient } from "../utils/apiClient";
import { catalogImageType, importCatalogFile } from "./catalogMedia";

vi.mock("../utils/apiClient", () => ({ apiClient: { get: vi.fn(), post: vi.fn() } }));

describe("catalog import receipts", () => {
  const library = "test-library";
  let row, signal;
  beforeEach(() => {
    vi.resetAllMocks();
    row = { file: new File(["photo"], "sample.png", { type: "image/png" }), key: "request-key" };
    signal = new AbortController().signal;
  });
  afterEach(() => vi.useRealTimers());

  it("reads the scoped receipt even if the repeated upload is already published", async () => {
    apiClient.post.mockResolvedValue({ data: { assetId: "asset", state: "published" } });
    apiClient.get.mockResolvedValue({ data: { assetId: "asset", state: "published", visible: false } });
    expect((await importCatalogFile(row, library, signal)).visible).toBe(false);
    expect(apiClient.post).toHaveBeenCalledWith("/pictures/import", row.file, expect.objectContaining({
      headers: { "Content-Type": "image/png", "Idempotency-Key": "request-key" },
    }));
    expect(apiClient.get).toHaveBeenCalledWith("/pictures/import/asset", expect.objectContaining({
      params: { workspaceLibraryId: library }, signal,
    }));
  });

  it("retries the receipt of accepted bytes after a transport failure", async () => {
    apiClient.post.mockResolvedValue({ data: { assetId: "asset", state: "queued" } });
    apiClient.get.mockRejectedValueOnce(Error("offline")).mockResolvedValueOnce({
      data: { assetId: "asset", state: "published", visible: true, pictureId: 7 },
    });
    await expect(importCatalogFile(row, library, signal)).rejects.toThrow("offline");
    expect((await importCatalogFile(row, library, signal)).pictureId).toBe(7);
    expect(apiClient.post).toHaveBeenCalledTimes(1);
  });

  it("leaves a pending receipt available to retry", async () => {
    vi.useFakeTimers();
    row.assetId = "waiting";
    apiClient.get.mockResolvedValue({ data: { state: "publishing" } });
    const pending = expect(importCatalogFile(row, library, signal)).rejects.toThrow("pending");
    await vi.advanceTimersByTimeAsync(62000);
    await pending;
    expect(row.assetId).toBe("waiting");
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it("accepts only JPEG and PNG imports", () => {
    expect(catalogImageType(row.file)).toBe("image/png");
    expect(catalogImageType(new File(["jpeg"], "FOO.JPEG"))).toBe("image/jpeg");
    expect(catalogImageType(new File(["movie"], "foo.mp4", { type: "video/mp4" }))).toBeNull();
  });
});
