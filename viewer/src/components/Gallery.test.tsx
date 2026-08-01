import { beforeEach, describe, it, expect, vi } from "vitest";
import { act, render, screen, waitFor, fireEvent } from "@testing-library/react";
import { Gallery } from "./Gallery";

const DECK_CACHE_KEY = "slidecast:decks:v2:active:all";

const makeApi = (decks: any[], overrides: Record<string, any> = {}) =>
  ({
    listDecks: vi.fn().mockResolvedValue(decks),
    listGroups: vi.fn().mockResolvedValue([]),
    getDeck: vi.fn().mockResolvedValue(alpha),
    restore: vi.fn().mockResolvedValue({}),
    softDelete: vi.fn().mockResolvedValue({}),
    hardDelete: vi.fn().mockResolvedValue({}),
    share: vi.fn().mockResolvedValue({ token: "TOK", url: "/p/TOK" }),
    unshare: vi.fn().mockResolvedValue({}),
    republish: vi.fn().mockResolvedValue({ token: "TOK2", url: "/p/TOK2" }),
    downloadUrl: vi.fn().mockResolvedValue({ downloadUrl: "https://cdn/f.html" }),
    getViews: vi
      .fn()
      .mockResolvedValue({ total: 5, byDay: [{ date: "2026-07-21", count: 5 }] }),
    downloadViews: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  }) as any;

const alpha = {
  deckId: "a",
  title: "Alpha",
  tags: ["quarterly"],
  status: "active",
  currentVersion: 1,
  versions: [
    { n: 1, createdAt: "t", thumbnailKey: "thumbnails/a/v1.png", sizeBytes: 1, pdfKey: null },
  ],
  createdAt: "t",
  updatedAt: "t",
  group: null,
  alias: null,
  publicToken: null,
};

const summaryAlpha = {
  ...alpha,
  versions: undefined,
  versionCount: 1,
  thumbUrl: "https://signed.example/thumbnails/a/v1.png",
};

describe("Gallery", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
  });

  it("renders deck cards from api", async () => {
    const api = makeApi([alpha]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());
    expect(api.listDecks).toHaveBeenCalledWith("active", undefined);
  });

  it("paints a fresh session cache immediately, then revalidates and replaces it", async () => {
    const now = 1_800_000_000_000;
    vi.spyOn(Date, "now").mockReturnValue(now);
    window.sessionStorage.setItem(
      DECK_CACHE_KEY,
      JSON.stringify({
        savedAt: now - 30_000,
        decks: [{ ...summaryAlpha, title: "Cached Alpha" }],
      }),
    );
    const getItem = vi.spyOn(window.sessionStorage, "getItem");
    const setItem = vi.spyOn(window.sessionStorage, "setItem");
    let resolveDecks: (decks: any[]) => void = () => {};
    const api = makeApi([], {
      listDecks: vi.fn().mockImplementation(
        () => new Promise<any[]>((resolve) => {
          resolveDecks = resolve;
        }),
      ),
    });

    render(<Gallery api={api} onLogout={() => {}} />);

    expect(screen.getByText("Cached Alpha")).toBeTruthy();
    expect(screen.queryByText("불러오는 중...")).toBeNull();
    expect(getItem).toHaveBeenCalledWith(DECK_CACHE_KEY);
    expect(api.listDecks).toHaveBeenCalledWith("active", undefined);

    await act(async () => {
      resolveDecks([{ ...summaryAlpha, title: "Fresh Alpha" }]);
    });
    await waitFor(() => expect(screen.getByText("Fresh Alpha")).toBeTruthy());
    expect(screen.queryByText("Cached Alpha")).toBeNull();

    const [, raw] = setItem.mock.calls[setItem.mock.calls.length - 1] ?? [];
    expect(JSON.parse(String(raw))).toEqual({
      savedAt: now,
      decks: [{ ...summaryAlpha, title: "Fresh Alpha" }],
    });
  });

  it("ignores a session cache older than ten minutes", async () => {
    const now = 1_800_000_000_000;
    vi.spyOn(Date, "now").mockReturnValue(now);
    window.sessionStorage.setItem(
      DECK_CACHE_KEY,
      JSON.stringify({
        savedAt: now - 10 * 60 * 1000 - 1,
        decks: [{ ...summaryAlpha, title: "Expired Alpha" }],
      }),
    );
    const api = makeApi([{ ...summaryAlpha, title: "Fresh Alpha" }]);

    render(<Gallery api={api} onLogout={() => {}} />);

    expect(screen.queryByText("Expired Alpha")).toBeNull();
    await waitFor(() => expect(screen.getByText("Fresh Alpha")).toBeTruthy());
  });

  it("keeps a fresh cached gallery when background revalidation fails", async () => {
    const now = 1_800_000_000_000;
    vi.spyOn(Date, "now").mockReturnValue(now);
    window.sessionStorage.setItem(
      DECK_CACHE_KEY,
      JSON.stringify({
        savedAt: now - 30_000,
        decks: [{ ...summaryAlpha, title: "Cached Alpha" }],
      }),
    );
    const api = makeApi([], {
      listDecks: vi.fn().mockRejectedValue(new Error("offline")),
    });

    render(<Gallery api={api} onLogout={() => {}} />);

    expect(screen.getByText("Cached Alpha")).toBeTruthy();
    await waitFor(() => expect(api.listDecks).toHaveBeenCalled());
    expect(screen.getByText("Cached Alpha")).toBeTruthy();
  });

  it("lazy-loads summary and version thumbnails without changing their aspect boxes", async () => {
    const detail = {
      ...alpha,
      versions: [
        {
          ...alpha.versions[0],
          thumbUrl: "https://signed.example/thumbnails/a/v1-detail.png",
        },
      ],
    };
    const api = makeApi([summaryAlpha], {
      getDeck: vi.fn().mockResolvedValue(detail),
    });
    const { container } = render(<Gallery api={api} onLogout={() => {}} />);

    const cardImage = await screen.findByAltText("Alpha");
    expect(cardImage.getAttribute("loading")).toBe("lazy");
    expect(cardImage.getAttribute("decoding")).toBe("async");
    expect((cardImage.parentElement as HTMLElement).style.aspectRatio).toBe("16 / 9");

    fireEvent.click(screen.getByRole("button", { name: "버전" }));
    await waitFor(() => expect(api.getDeck).toHaveBeenCalledWith("a"));
    const versionImage = await waitFor(() => {
      const image = container.querySelector(
        'img[src="https://signed.example/thumbnails/a/v1-detail.png"]',
      );
      expect(image).toBeTruthy();
      return image as HTMLImageElement;
    });
    // Version-menu images are NOT lazy on purpose: the menu re-fetches
    // fresh presigned URLs on open, and deferring the request past their
    // 15-minute expiry would 403. The short list makes eager loading cheap.
    expect(versionImage.getAttribute("loading")).toBeNull();
    expect(versionImage.getAttribute("decoding")).toBe("async");
    expect(versionImage.style.aspectRatio).toBe("16 / 9");
  });

  it("matches a query against tags, not just the title", async () => {
    const api = makeApi([alpha]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());

    // "quarterly" matches the tag, not the title "Alpha".
    fireEvent.change(screen.getByPlaceholderText("검색"), {
      target: { value: "quarterly" },
    });
    expect(screen.getByText("Alpha")).toBeTruthy();

    // A query matching neither title nor tags hides the card.
    fireEvent.change(screen.getByPlaceholderText("검색"), {
      target: { value: "zzz-nomatch" },
    });
    expect(screen.queryByText("Alpha")).toBeNull();
  });

  it("shows a restore action in the archived view that calls api.restore", async () => {
    const archived = { ...alpha, status: "archived" };
    const api = makeApi([archived]);
    render(<Gallery api={api} onLogout={() => {}} />);

    // Switch to the archived view.
    fireEvent.click(screen.getByRole("button", { name: "보관함" }));
    await waitFor(() =>
      expect(api.listDecks).toHaveBeenCalledWith("archived", undefined),
    );
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());

    const restoreBtn = await screen.findByRole("button", { name: "복원" });
    fireEvent.click(restoreBtn);
    await waitFor(() => expect(api.restore).toHaveBeenCalledWith("a"));
  });

  it("renders a placeholder (not a /null image) when the current version has no thumbnail", async () => {
    const pending = {
      ...alpha,
      deckId: "b",
      title: "Pending",
      versions: [{ n: 1, createdAt: "t", thumbnailKey: null, sizeBytes: 1 }],
    };
    const { container } = render(
      <Gallery api={makeApi([pending])} onLogout={() => {}} />,
    );
    await waitFor(() => expect(screen.getByText("Pending")).toBeTruthy());

    // No img should point at "/null".
    const imgs = Array.from(container.querySelectorAll("img"));
    expect(imgs.some((i) => (i.getAttribute("src") ?? "").includes("null"))).toBe(false);
    // The placeholder copy is shown instead.
    expect(screen.getByText("생성 중...")).toBeTruthy();
  });

  it("opens share modal, calls api.share and shows the public link", async () => {
    const api = makeApi([alpha]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "공유" }));
    // Modal shows "공유하기" primary button since no token yet.
    const shareBtn = await screen.findByRole("button", { name: "공유하기" });
    fireEvent.click(shareBtn);

    await waitFor(() => expect(api.share).toHaveBeenCalledWith("a"));
    // After share resolves, a readonly link input appears with /p/TOK.
    const link = await screen.findByDisplayValue(/\/p\/TOK$/);
    expect(link).toBeTruthy();
    expect((link as HTMLInputElement).readOnly).toBe(true);
  });

  it("shows a public badge for decks with a publicToken", async () => {
    const pub = { ...alpha, deckId: "p", title: "Public Deck", publicToken: "TOK" };
    const api = makeApi([pub]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Public Deck")).toBeTruthy());
    expect(screen.getByText("공개")).toBeTruthy();
  });

  it("shows a view-count badge for public decks with viewCount", async () => {
    const pub = {
      ...alpha,
      deckId: "p",
      title: "Public Deck",
      publicToken: "TOK",
      viewCount: 5,
    };
    const api = makeApi([pub]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Public Deck")).toBeTruthy());
    expect(screen.getByTestId("view-count-badge").textContent).toContain("5");
  });

  it("opening share modal for a shared deck fetches views and renders total", async () => {
    const pub = {
      ...alpha,
      deckId: "p",
      title: "Public Deck",
      publicToken: "TOK",
      viewCount: 5,
    };
    const api = makeApi([pub]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Public Deck")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "공유" }));
    await waitFor(() => expect(api.getViews).toHaveBeenCalledWith("p"));
    await waitFor(() =>
      expect(screen.getByTestId("views-total").textContent).toContain("5"),
    );
    // Export CSV button calls downloadViews.
    fireEvent.click(screen.getByRole("button", { name: "CSV 내보내기" }));
    await waitFor(() => expect(api.downloadViews).toHaveBeenCalledWith("p", "csv"));
  });

  it("HTML download calls api.downloadUrl and opens the returned url", async () => {
    const api = makeApi([alpha]);
    // Spy on anchor click since JSDOM/happy-dom won't navigate.
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "HTML" }));
    await waitFor(() =>
      expect(api.downloadUrl).toHaveBeenCalledWith("a", "html", undefined),
    );
    expect(clickSpy).toHaveBeenCalled();
    clickSpy.mockRestore();
  });

  it("PDF button is disabled when the current version has no pdfKey", async () => {
    const api = makeApi([alpha]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());
    const pdfBtn = screen.getByRole("button", { name: "PDF" }) as HTMLButtonElement;
    expect(pdfBtn.disabled).toBe(true);
    expect(pdfBtn.title).toBe("PDF 생성 중");
  });

  it("upload passes the selected real group to createUpload", async () => {
    const api = makeApi([], {
      listGroups: vi.fn().mockResolvedValue([{ groupId: "mkt", name: "Marketing" }]),
      createUpload: vi.fn().mockResolvedValue({ uploadUrl: "https://u/1", deckId: "x", version: 1 }),
      uploadFile: vi.fn().mockResolvedValue(undefined),
    });
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Marketing")).toBeTruthy());

    fireEvent.click(screen.getByText("Marketing"));
    await waitFor(() => expect(api.listDecks).toHaveBeenCalledWith("active", "mkt"));

    const file = new File(["<html/>"], "brief.html", { type: "text/html" });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() =>
      expect(api.createUpload).toHaveBeenCalledWith("brief.html", "brief", [], "mkt"),
    );
  });

  it("upload does not send __unassigned__ sentinel as a group id", async () => {
    const api = makeApi([], {
      listGroups: vi.fn().mockResolvedValue([{ groupId: "mkt", name: "Marketing" }]),
      createUpload: vi.fn().mockResolvedValue({ uploadUrl: "https://u/1", deckId: "x", version: 1 }),
      uploadFile: vi.fn().mockResolvedValue(undefined),
    });
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("미분류")).toBeTruthy());

    fireEvent.click(screen.getByText("미분류"));
    await waitFor(() =>
      expect(api.listDecks).toHaveBeenCalledWith("active", "__unassigned__"),
    );

    const file = new File(["<html/>"], "brief.html", { type: "text/html" });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() =>
      expect(api.createUpload).toHaveBeenCalledWith("brief.html", "brief", [], undefined),
    );
  });

  it("upload with no group selected calls createUpload with undefined group", async () => {
    const api = makeApi([], {
      createUpload: vi.fn().mockResolvedValue({ uploadUrl: "https://u/1", deckId: "x", version: 1 }),
      uploadFile: vi.fn().mockResolvedValue(undefined),
    });
    render(<Gallery api={api} onLogout={() => {}} />);
    // Wait for initial listDecks (no group).
    await waitFor(() => expect(api.listDecks).toHaveBeenCalledWith("active", undefined));

    const file = new File(["<html/>"], "brief.html", { type: "text/html" });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() =>
      expect(api.createUpload).toHaveBeenCalledWith("brief.html", "brief", [], undefined),
    );
  });

  it("deleting an active deck asks for confirmation before archiving", async () => {
    const api = makeApi([alpha]);
    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());

    // Declined confirm: softDelete must NOT run.
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(screen.getByRole("button", { name: "삭제" }));
    await Promise.resolve();
    expect(confirmSpy).toHaveBeenCalled();
    expect(api.softDelete).not.toHaveBeenCalled();

    // Accepted confirm: softDelete runs.
    confirmSpy.mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "삭제" }));
    await waitFor(() => expect(api.softDelete).toHaveBeenCalledWith("a"));
    confirmSpy.mockRestore();
  });

  it("clicking the Slidecast header returns home (reloads at /)", async () => {
    const api = makeApi([alpha]);
    const replaceSpy = vi
      .spyOn(window.history, "replaceState")
      .mockImplementation(() => {});
    const reloadSpy = vi.fn();
    const orig = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...orig, reload: reloadSpy },
    });

    render(<Gallery api={api} onLogout={() => {}} />);
    await waitFor(() => expect(screen.getByText("Alpha")).toBeTruthy());

    fireEvent.click(screen.getByText("Slidecast"));
    expect(replaceSpy).toHaveBeenCalledWith({}, "", "/");
    expect(reloadSpy).toHaveBeenCalled();

    Object.defineProperty(window, "location", { configurable: true, value: orig });
    replaceSpy.mockRestore();
  });

  it("renders group sidebar and matches alias in search", async () => {
    const aliased = { ...alpha, deckId: "c", title: "Roadmap", alias: "road" };
    const api = makeApi([aliased], {
      listGroups: vi.fn().mockResolvedValue([
        { groupId: "mkt", name: "Marketing" },
      ]),
    });
    render(<Gallery api={api} onLogout={() => {}} />);

    await waitFor(() => expect(screen.getAllByText("Marketing").length).toBeGreaterThan(0));
    await waitFor(() => expect(screen.getByText("Roadmap")).toBeTruthy());

    // Alias-only query keeps the deck visible.
    fireEvent.change(screen.getByPlaceholderText("검색"), {
      target: { value: "road" },
    });
    expect(screen.getByText("Roadmap")).toBeTruthy();
  });
});

describe("Gallery pdfReady polling", () => {
  it("re-enables the PDF button automatically once generation completes", async () => {
    vi.useFakeTimers();
    try {
      const rendering = { ...alpha, versions: undefined, pdfReady: false };
      const ready = { ...rendering, pdfReady: true };
      const listDecks = vi
        .fn()
        .mockResolvedValueOnce([rendering])
        .mockResolvedValue([ready]);
      const api = makeApi([], { listDecks });
      render(<Gallery api={api} onLogout={() => {}} />);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(listDecks).toHaveBeenCalledTimes(1);
      // first backoff tick (~6s) re-fetches and flips pdfReady
      await act(async () => {
        await vi.advanceTimersByTimeAsync(7000);
      });
      expect(listDecks.mock.calls.length).toBeGreaterThanOrEqual(2);
      // once everything is ready the poller must stop
      const calls = listDecks.mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60000);
      });
      expect(listDecks.mock.calls.length).toBe(calls);
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops a stale-scope response when the user switches to archived mid-poll", async () => {
    vi.useFakeTimers();
    try {
      const rendering = { ...alpha, versions: undefined, pdfReady: false };
      const archivedDeck = {
        ...alpha,
        deckId: "z",
        title: "Zeta",
        status: "archived",
        versions: undefined,
        pdfReady: true,
      };
      let resolveSlowActive: ((v: any[]) => void) | null = null;
      const listDecks = vi.fn().mockImplementation((s: string) => {
        if (s === "archived") return Promise.resolve([archivedDeck]);
        if (listDecks.mock.calls.filter((c) => c[0] !== "archived").length === 1) {
          return Promise.resolve([rendering]);
        }
        // slow active poll response, resolved manually AFTER the scope switch
        return new Promise((res) => {
          resolveSlowActive = res;
        });
      });
      const api = makeApi([], { listDecks });
      render(<Gallery api={api} onLogout={() => {}} />);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      // poller fires into the pending slow response
      await act(async () => {
        await vi.advanceTimersByTimeAsync(7000);
      });
      // user switches to archived while the active poll is in flight
      fireEvent.click(screen.getByText("보관함"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(screen.getByText("Zeta")).toBeTruthy();
      // the stale active response lands late — it must NOT replace the list
      await act(async () => {
        resolveSlowActive?.([rendering]);
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(screen.queryByText("Alpha")).toBeNull();
      expect(screen.getByText("Zeta")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a slow same-scope poll response never overwrites a fresher list", async () => {
    vi.useFakeTimers();
    try {
      const rendering = { ...alpha, versions: undefined, pdfReady: false };
      const renamed = { ...rendering, title: "Alpha v2", pdfReady: true };
      let resolveSlowPoll: ((v: any[]) => void) | null = null;
      let call = 0;
      const listDecks = vi.fn().mockImplementation(() => {
        call += 1;
        if (call === 1) return Promise.resolve([rendering]);
        if (call === 2)
          return new Promise((res) => {
            resolveSlowPoll = res; // the poller's request, kept in flight
          });
        return Promise.resolve([renamed]); // fresher explicit reload
      });
      const api = makeApi([], { listDecks });
      render(<Gallery api={api} onLogout={() => {}} />);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      // poller fires (call 2) and hangs
      await act(async () => {
        await vi.advanceTimersByTimeAsync(7000);
      });
      // a fresher reload is issued while the poll is still in flight
      // (simulates restore/group-move immediately refreshing the list)
      fireEvent.click(screen.getByText("보관함"));
      fireEvent.click(screen.getByText("활성"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(screen.getByText("Alpha v2")).toBeTruthy();
      // the stale poll response lands late — it must be dropped
      await act(async () => {
        resolveSlowPoll?.([rendering]);
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(screen.getByText("Alpha v2")).toBeTruthy();
      expect(screen.queryByText(/^Alpha$/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a stale deleteGroup closure cannot steal the ticket from the all-groups refresh", async () => {
    // Real group-deletion race: the user is inside group g1 and deletes it.
    // deleteGroup's OLD closure (captured selectedGroup="g1") runs
    // setSelectedGroup(null) -> await reloadGroups() -> void reload().
    // While reloadGroups hangs, the scope-change effect issues the correct
    // all-groups fetch (kept in flight). When reloadGroups resolves, the
    // stale closure calls reload() with g="g1" — the issue-time guard must
    // refuse it (no new listDecks call, no ticket theft) so the in-flight
    // all-groups response still commits.
    vi.useFakeTimers();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const inGroup = { ...alpha, versions: undefined, pdfReady: true, group: "g1" };
      const allDecks = [
        { ...alpha, versions: undefined, pdfReady: true },
        { ...alpha, deckId: "b", title: "Beta", versions: undefined, pdfReady: true },
      ];
      let resolveAll: ((v: unknown[]) => void) | undefined;
      const staleScopeCalls: unknown[] = [];
      const listDecks = vi.fn().mockImplementation((_s: string, grp?: string) => {
        if (grp === "g1") {
          staleScopeCalls.push(grp);
          return Promise.resolve([inGroup]);
        }
        return new Promise<unknown[]>((res) => {
          resolveAll = res; // the correct all-groups refresh, kept in flight
        });
      });
      let resolveGroupsReload: ((v: unknown[]) => void) | undefined;
      const listGroups = vi
        .fn()
        .mockResolvedValueOnce([{ groupId: "g1", name: "G1" }])
        .mockImplementation(
          () =>
            new Promise<unknown[]>((res) => {
              resolveGroupsReload = res; // deleteGroup's reloadGroups, deferred
            }),
        );
      const deleteGroupApi = vi.fn().mockResolvedValue({});
      const api = makeApi([], { listDecks, listGroups, deleteGroup: deleteGroupApi });
      render(<Gallery api={api} onLogout={() => {}} />);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      // enter group g1 (issues + resolves the g1-scope fetch)
      fireEvent.click(screen.getByText("G1"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      const g1CallsBefore = staleScopeCalls.length;
      expect(screen.getByText("Alpha")).toBeTruthy();
      // delete the selected group via the real UI path
      fireEvent.click(screen.getByTitle("그룹 삭제"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      // scope-change effect has issued the all-groups fetch (hanging);
      // now let the stale closure's reloadGroups resolve -> it calls reload()
      // with the captured g1 scope
      await act(async () => {
        resolveGroupsReload?.([]);
        await vi.advanceTimersByTimeAsync(10);
      });
      // the guard must have refused the stale g1 request entirely
      expect(staleScopeCalls.length).toBe(g1CallsBefore);
      // and the correct all-groups response must still commit
      await act(async () => {
        resolveAll?.(allDecks);
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(screen.getByText("Beta")).toBeTruthy();
    } finally {
      confirmSpy.mockRestore();
      vi.useRealTimers();
    }
  });
});
