import { useEffect, useRef, useState } from "react";
import type { Deck, Group } from "../types";
import type { createApi } from "../api";
import { DeckCard } from "./DeckCard";
import { Player } from "./Player";
import { VersionMenu } from "./VersionMenu";
import { UploadZone } from "./UploadZone";
import { GroupSidebar } from "./GroupSidebar";
import { ShareModal } from "./ShareModal";
import { Footer } from "./Footer";

// A 401/403 is an expired session; App's onUnauthorized handler already
// prompts re-login, so per-action handlers skip their own error alert to
// avoid a confusing double message.
const isAuthError = (err: unknown) =>
  err instanceof Error && (err.message.includes("401") || err.message.includes("403"));

type Api = ReturnType<typeof createApi>;

const DECK_CACHE_KEY = "slidecast:decks:v2:active:all";
const DECK_CACHE_TTL_MS = 10 * 60 * 1000;

interface DeckCache {
  savedAt: number;
  decks: Deck[];
}

const readDeckCache = (): DeckCache | null => {
  try {
    const raw = window.sessionStorage.getItem(DECK_CACHE_KEY);
    if (!raw) return null;
    const cached = JSON.parse(raw) as Partial<DeckCache>;
    const age = Date.now() - (cached.savedAt ?? 0);
    if (
      typeof cached.savedAt !== "number" ||
      !Array.isArray(cached.decks) ||
      age < 0 ||
      age >= DECK_CACHE_TTL_MS
    ) {
      return null;
    }
    return { savedAt: cached.savedAt, decks: cached.decks };
  } catch {
    return null;
  }
};

const writeDeckCache = (decks: Deck[]) => {
  try {
    window.sessionStorage.setItem(
      DECK_CACHE_KEY,
      JSON.stringify({ savedAt: Date.now(), decks }),
    );
  } catch {
    // Storage can be unavailable in restricted browsing modes.
  }
};

export interface GalleryProps {
  api: Api;
  onLogout: () => void;
}

export function Gallery({ api, onLogout }: GalleryProps) {
  const [initialCache] = useState<DeckCache | null>(readDeckCache);
  const [decks, setDecks] = useState<Deck[]>(() => initialCache?.decks ?? []);
  const [groups, setGroups] = useState<Group[]>([]);
  const [status, setStatus] = useState<"active" | "archived">("active");
  const [query, setQuery] = useState("");
  const [playing, setPlaying] = useState<string | null>(null);
  const [versionsOf, setVersionsOf] = useState<Deck | null>(null);
  const [sharingOf, setSharingOf] = useState<Deck | null>(null);
  const [loading, setLoading] = useState(initialCache === null);
  const [selectedGroup, setSelectedGroup] = useState<string | null>(null);

  // Monotonic request id: every list fetch takes a ticket at ISSUE time and
  // only the most recently issued request may commit its response. This
  // kills two races with one mechanism: (a) a stale-scope response landing
  // after the user switched status/group (worst case: active decks shown
  // in the archived view, exposing hard-delete), and (b) same-scope
  // overlap, e.g. a slow pdfReady poll response overwriting the fresher
  // list a restore/delete just committed.
  const listReqId = useRef(0);
  // Commit-time scope check: refs always reflect the scope on screen, so a
  // late reload() issued from a closure that captured an older scope cannot
  // commit an off-screen deck set even though it holds the newest ticket.
  const statusRef = useRef(status);
  statusRef.current = status;
  const groupRef = useRef(selectedGroup);
  groupRef.current = selectedGroup;

  // Latest-reload ref: deferred callers (post-upload timer) go through this
  // so they always refresh the scope the user is CURRENTLY viewing.
  const reloadRef = useRef<() => Promise<void>>(async () => {});

  const reload = async (
    s: "active" | "archived" = status,
    g: string | null = selectedGroup,
  ) => {
    // Issue-time guard: a caller whose closure captured an older scope must
    // not take a ticket at all — otherwise it would invalidate the correct
    // in-flight refresh (ticket theft) and both responses would be dropped,
    // leaving a stale list on screen with no follow-up fetch.
    if (s !== statusRef.current || g !== groupRef.current) return;
    const ticket = ++listReqId.current;
    setLoading(true);
    try {
      const groupParam = g === null ? undefined : g;
      const ds = await api.listDecks(s, groupParam);
      if (ticket !== listReqId.current) return;
      if (s !== statusRef.current || g !== groupRef.current) return;
      setDecks(ds);
      // Cache ONLY the default scope (active, all groups): the initial
      // paint always hydrates that scope, so persisting an archived or
      // group-filtered result would resurface the wrong deck set (and
      // archived decks with active-only actions) after a reload.
      if (s === "active" && g === null) writeDeckCache(ds);
    } catch {
      // Keep the last rendered list, including a fresh session cache.
    } finally {
      setLoading(false);
    }
  };

  reloadRef.current = () => reload(status, selectedGroup);

  const reloadGroups = async () => {
    try {
      const gs = await api.listGroups();
      setGroups(gs);
    } catch (err) {
      console.error("listGroups failed:", err);
    }
  };

  useEffect(() => {
    void reloadGroups();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    void reload(status, selectedGroup);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status, selectedGroup]);

  // PDF generation is asynchronous (thumbnail Lambda writes pdfKey last,
  // ~2s per slide), so a freshly uploaded deck lists pdfReady=false long
  // after the one-shot post-upload reload. Poll with a bounded backoff
  // while any visible deck is still rendering, then stop — without this
  // the download button stays disabled until a manual refresh.
  useEffect(() => {
    if (!decks.some((d) => d.pdfReady === false)) return;
    let attempt = 0;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let cancelled = false;
    const tick = () => {
      if (cancelled || attempt >= 10) return;
      attempt += 1;
      timer = setTimeout(() => {
        // Poll the scope this effect was armed for; the scope-generation
        // guard in reload() drops the response if the user has switched
        // status/group meanwhile (and this effect is re-created below).
        void reload(status, selectedGroup).then(() => {
          if (!cancelled) tick();
        });
      }, Math.min(4000 + attempt * 2000, 15000));
    };
    tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [decks.some((d) => d.pdfReady === false), status, selectedGroup]);

  const upload = async (file: File) => {
    const title = file.name.replace(/\.html?$/i, "");
    const g =
      selectedGroup && selectedGroup !== "__unassigned__" ? selectedGroup : undefined;
    const { uploadUrl } = await api.createUpload(file.name, title, [], g);
    await api.uploadFile(uploadUrl, file);
    // Refresh whatever scope the user is on when the timer fires; the
    // request-id guard drops this response if anything fresher was issued.
    setTimeout(() => {
      void reloadRef.current();
    }, 2500);
  };

  const play = async (d: Deck) => {
    try {
      const { playUrl } = await api.playUrl(d.deckId);
      setPlaying(playUrl);
    } catch (err) {
      console.error("play failed:", err);
    }
  };

  const q = query.toLowerCase();
  const shown = decks.filter(
    (d) =>
      d.title.toLowerCase().includes(q) ||
      (d.tags ?? []).some((t) => t.toLowerCase().includes(q)) ||
      (d.alias ?? "").toLowerCase().includes(q),
  );

  const archived = status === "archived";

  const createGroup = async (name: string) => {
    try {
      await api.createGroup(name);
      await reloadGroups();
    } catch (err) {
      console.error("createGroup failed:", err);
      if (!isAuthError(err)) alert("그룹 생성 실패");
    }
  };

  const deleteGroup = async (groupId: string) => {
    try {
      await api.deleteGroup(groupId);
      if (selectedGroup === groupId) setSelectedGroup(null);
      await reloadGroups();
      void reload();
    } catch (err) {
      console.error("deleteGroup failed:", err);
      if (!isAuthError(err)) alert("그룹 삭제 실패");
    }
  };

  const moveGroup = async (deckId: string, groupId: string | null) => {
    await api.setGroup(deckId, groupId);
    void reload();
  };

  const download = async (deckId: string, format: "html" | "pdf", version?: number) => {
    try {
      const { downloadUrl } = await api.downloadUrl(deckId, format, version);
      const a = document.createElement("a");
      a.href = downloadUrl;
      a.rel = "noopener";
      // Some browsers ignore clicks on anchors that aren't in the DOM.
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch (err) {
      console.error("download failed:", err);
      if (!isAuthError(err)) alert("다운로드 실패");
    }
  };

  const setAlias = async (deckId: string, alias: string | null) => {
    // Let errors propagate so DeckCard can render inline (409/400) feedback.
    await api.setAlias(deckId, alias);
    void reload();
  };

  return (
    <div style={{ padding: "32px 40px 80px", maxWidth: 1440, margin: "0 auto" }}>
      <header
        style={{
          display: "flex",
          alignItems: "center",
          gap: 14,
          marginBottom: 28,
          flexWrap: "wrap",
        }}
      >
        <div
          className="grad-text"
          onClick={() => {
            window.history.replaceState({}, "", "/");
            window.location.reload();
          }}
          title="홈으로"
          style={{
            fontSize: 34,
            fontWeight: 800,
            letterSpacing: "-0.03em",
            cursor: "pointer",
          }}
        >
          Slidecast
        </div>
        <div
          style={{
            color: "var(--text-dim)",
            fontSize: 13,
            marginLeft: 4,
            marginTop: 4,
          }}
        >
          {archived ? "보관함" : "활성 덱"}
          {!loading && ` · ${shown.length}`}
        </div>
        <div style={{ flex: 1 }} />
        <input
          placeholder="검색"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          style={{
            padding: "10px 16px",
            borderRadius: 12,
            border: "1px solid var(--border)",
            background: "var(--surface)",
            color: "var(--text)",
            fontSize: 14,
            minWidth: 240,
            outline: "none",
          }}
        />
        <button
          className="btn-ghost"
          onClick={() => setStatus(archived ? "active" : "archived")}
        >
          {archived ? "활성" : "보관함"}
        </button>
        <button className="btn-ghost" onClick={onLogout}>
          로그아웃
        </button>
      </header>

      <div style={{ display: "flex", gap: 24, alignItems: "flex-start" }}>
        <GroupSidebar
          groups={groups}
          selected={selectedGroup}
          onSelect={setSelectedGroup}
          onCreate={createGroup}
          onDelete={deleteGroup}
        />

        <div style={{ flex: 1, minWidth: 0 }}>
          {!archived && (
            <div style={{ marginBottom: 32 }}>
              <UploadZone onUpload={upload} />
            </div>
          )}

          {loading && decks.length === 0 ? (
            <div style={{ color: "var(--text-dim)", padding: 40, textAlign: "center" }}>
              불러오는 중...
            </div>
          ) : shown.length === 0 ? (
            <div
              style={{
                color: "var(--text-dim)",
                padding: 60,
                textAlign: "center",
                border: "1px dashed var(--border)",
                borderRadius: 16,
              }}
            >
              {archived
                ? "보관된 덱이 없습니다."
                : "아직 덱이 없습니다. HTML을 업로드해 시작하세요."}
            </div>
          ) : (
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(auto-fill, minmax(320px, 1fr))",
                gap: 24,
              }}
            >
              {shown.map((d) => (
                <DeckCard
                  key={d.deckId}
                  deck={d}
                  archived={archived}
                  groups={groups}
                  onPlay={() => play(d)}
                  onRefreshThumb={async () => {
                    try {
                      const detail = await api.getDeck(d.deckId);
                      const cur = detail.versions?.find(
                        (v) => v.n === detail.currentVersion,
                      );
                      return cur?.thumbUrl ?? detail.thumbUrl ?? null;
                    } catch {
                      return null;
                    }
                  }}
                  onVersions={async () => {
                    // Re-fetch so presigned thumbUrls are fresh; the list
                    // copy may be older than their 15-minute expiry.
                    try {
                      const detail = await api.getDeck(d.deckId);
                      if (detail.versions) setVersionsOf(detail);
                    } catch {
                      // Leave the menu closed when the detail request fails.
                    }
                  }}
                  onMoveGroup={
                    archived ? undefined : (gid) => moveGroup(d.deckId, gid)
                  }
                  onSetAlias={
                    archived ? undefined : (a) => setAlias(d.deckId, a)
                  }
                  onShare={archived ? undefined : () => setSharingOf(d)}
                  onDownload={
                    archived ? undefined : (fmt) => download(d.deckId, fmt)
                  }
                  onRestore={
                    archived
                      ? async () => {
                          try {
                            await api.restore(d.deckId);
                            await reload();
                          } catch (err) {
                            console.error("restore failed:", err);
                            if (!isAuthError(err)) alert("복원 실패");
                          }
                        }
                      : undefined
                  }
                  onDelete={async () => {
                    try {
                      if (archived) {
                        if (!confirm(`${d.title}을(를) 영구 삭제할까요?`)) return;
                        await api.hardDelete(d.deckId);
                      } else {
                        if (!confirm(`${d.title}을(를) 보관함으로 옮길까요?`)) return;
                        await api.softDelete(d.deckId);
                      }
                      await reload();
                    } catch (err) {
                      console.error("delete failed:", err);
                      if (!isAuthError(err)) alert("삭제 실패");
                    }
                  }}
                />
              ))}
            </div>
          )}
        </div>
      </div>

      {versionsOf && (
        <div
          onClick={() => setVersionsOf(null)}
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(3,3,8,0.72)",
            display: "grid",
            placeItems: "center",
            zIndex: 50,
            backdropFilter: "blur(6px)",
            WebkitBackdropFilter: "blur(6px)",
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              background: "var(--bg-2)",
              padding: 28,
              borderRadius: 20,
              border: "1px solid var(--border)",
              boxShadow: "var(--shadow-lg)",
              maxHeight: "84vh",
              overflow: "auto",
            }}
          >
            <VersionMenu
              deck={versionsOf}
              onRollback={async (n) => {
                await api.setCurrent(versionsOf.deckId, n);
                setVersionsOf(null);
                void reload();
              }}
              onPlayVersion={async (n) => {
                try {
                  const { playUrl } = await api.playUrl(versionsOf.deckId, n);
                  setPlaying(playUrl);
                } catch (err) {
                  console.error("play failed:", err);
                }
                setVersionsOf(null);
              }}
              onDownload={(n, fmt) => download(versionsOf.deckId, fmt, n)}
            />
          </div>
        </div>
      )}

      {sharingOf && (
        <ShareModal
          deck={sharingOf}
          api={api}
          onClose={() => setSharingOf(null)}
          onChanged={async () => {
            await reload();
            // Refresh the modal's underlying deck reference so republish etc.
            // reflect the newest publicToken.
            const fresh = (await api.listDecks(status, selectedGroup === null ? undefined : selectedGroup))
              .find((d) => d.deckId === sharingOf.deckId);
            if (fresh) setSharingOf(fresh);
          }}
        />
      )}

      {playing && <Player src={playing} onClose={() => setPlaying(null)} />}

      <Footer />
    </div>
  );
}
