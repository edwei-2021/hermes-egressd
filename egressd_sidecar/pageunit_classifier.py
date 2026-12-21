"""CDP request-phase classifier for managed top-level browser pages.

The caller supplies the domain-registry destination bucket for EACH request
and the bucket's `unit: page` flag. This class never guesses a bucket from a
URL. On unknown parent/frame lineage it chooses `per_request`, preventing a
free child grant. No network I/O occurs here; the sidecar coordinates pending
open grants and invokes `commit_open` before releasing deferred children.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit


def canonical_main_url(url: str) -> str:
    """Keep path and query; strip fragment and normalize default port/host."""
    p = urlsplit(url)
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        raise ValueError("invalid main URL")
    if p.username is not None or p.password is not None:
        raise ValueError("userinfo forbidden")
    port = p.port
    host = p.hostname.lower().rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    default = 80 if p.scheme.lower() == "http" else 443
    authority = host + (f":{port}" if port and port != default else "")
    return urlunsplit((p.scheme.lower(), authority, p.path or "/", p.query, ""))


@dataclass(frozen=True)
class Decision:
    phase: str
    page_id: str | None = None
    top_target_id: str | None = None
    context_id: str | None = None
    capability: str | None = None
    reason: str | None = None
    close_previous: tuple[str, str] | None = None


@dataclass
class _Target:
    target_id: str
    kind: str
    context_id: str
    parent_id: str | None
    main_frame_id: str | None


@dataclass
class _Page:
    page_id: str
    context_id: str
    target_id: str
    bucket: str
    main_url: str
    state: str = "opening"  # opening, live, failed
    capability: str | None = None


class Classifier:
    def __init__(self):
        self.targets: dict[str, _Target] = {}  # CDP session -> target info
        self.by_id: dict[str, str] = {}         # targetId -> CDP session
        self.pages: dict[str, _Page] = {}      # top targetId -> current page
        self.redirects: dict[tuple[str, str], str] = {}  # (session, Fetch ID) -> page ID
        self.network_lineage: dict[tuple[str, str], str] = {}  # same Network ID
        self.soft_epochs: dict[str, tuple[str, str]] = {}  # target -> (main URL, bucket)

    def attach(self, session_id: str, target_id: str, kind: str,
               context_id: str, *, parent_id: str | None = None,
               main_frame_id: str | None = None) -> None:
        """Call after Page.getFrameTree has identified the true main frame."""
        if not all((session_id, target_id, context_id)):
            raise ValueError("missing target identity")
        self.targets[session_id] = _Target(target_id, kind, context_id,
                                           parent_id, main_frame_id)
        self.by_id[target_id] = session_id

    def main_frame(self, session_id: str, frame_id: str) -> None:
        t = self.targets.get(session_id)
        if t and t.kind == "page":
            t.main_frame_id = frame_id

    def _top(self, session_id: str) -> _Target | None:
        t = self.targets.get(session_id)
        if not t or t.kind not in ("page", "iframe"):
            return None
        seen = set()
        while t.kind != "page":
            if not t.parent_id or t.target_id in seen:
                return None
            seen.add(t.target_id)
            parent_session = self.by_id.get(t.parent_id)
            parent = self.targets.get(parent_session) if parent_session else None
            if not parent or parent.context_id != t.context_id:
                return None
            t = parent
        return t

    def classify(self, session_id: str, event: dict, *, bucket: str,
                 page_enabled: bool) -> Decision:
        if not page_enabled:
            return Decision("per_request", reason="bucket_request_mode")
        t = self.targets.get(session_id)
        top = self._top(session_id)
        if not t or not top or not top.main_frame_id:
            return Decision("per_request", reason="unverified_top_frame")
        request = event.get("request") or {}
        url = request.get("url")
        fetch_id = event.get("requestId")
        if not isinstance(url, str) or not isinstance(fetch_id, str):
            return Decision("per_request", reason="bad_cdp_event")
        is_top_document = (t.kind == "page" and t.target_id == top.target_id
                           and event.get("frameId") == top.main_frame_id
                           and event.get("resourceType") == "Document")
        old = self.pages.get(top.target_id)
        redirected = event.get("redirectedRequestId")
        netid = event.get("networkId")
        if is_top_document and old:
            prior = (self.redirects.get((session_id, redirected)) if redirected else None)
            if prior is None and isinstance(netid, str):
                prior = self.network_lineage.get((session_id, netid))
            if prior is None:
                prior = self.redirects.get((session_id, fetch_id))
            if (prior == old.page_id and old.bucket == bucket
                    and old.state != "failed"):
                self.redirects[(session_id, fetch_id)] = old.page_id
                if isinstance(netid, str):
                    self.network_lineage[(session_id, netid)] = old.page_id
                return self._child_decision(old)
            # A repeated top-level fetch of the same main address belongs to
            # the same page unit. The URL includes the query but no fragment.
            try:
                same_url = canonical_main_url(url) == old.main_url
            except ValueError:
                same_url = False
            if same_url and old.bucket == bucket and old.state != "failed":
                self.redirects[(session_id, fetch_id)] = old.page_id
                if isinstance(netid, str):
                    self.network_lineage[(session_id, netid)] = old.page_id
                # 同址重載＝同頁次，但這是**新一次文件載入**：hard cap
                # 由 daemon 以 page_reload phase 重設計數（Ed 12-21 (b)）。
                return self._child_decision(old, reload=True)
        if is_top_document:
            # A genuinely changed main address starts a fresh page epoch.
            closing = ((old.page_id, old.capability) if old and old.capability
                       else None)
            try:
                main_url = canonical_main_url(url)
            except ValueError:
                return Decision("per_request", reason="invalid_main_url",
                                close_previous=closing)
            page = _Page(uuid.uuid4().hex, top.context_id, top.target_id,
                         bucket, main_url)
            self.pages[top.target_id] = page
            self.soft_epochs.pop(top.target_id, None)
            self.redirects[(session_id, fetch_id)] = page.page_id
            if isinstance(netid, str):
                self.network_lineage[(session_id, netid)] = page.page_id
            return Decision("page_open", page.page_id, top.target_id,
                            top.context_id, close_previous=closing)
        soft = self.soft_epochs.get(top.target_id)
        if old is None and soft and soft[1] == bucket:
            page = _Page(uuid.uuid4().hex, top.context_id, top.target_id,
                         bucket, soft[0])
            self.pages[top.target_id] = page
            self.soft_epochs.pop(top.target_id, None)
            return Decision("page_open", page.page_id, top.target_id,
                            top.context_id)
        if old and old.bucket == bucket and old.state in ("opening", "live"):
            return self._child_decision(old)
        if old and old.bucket == bucket and old.state == "failed":
            return Decision("abort", reason="page_open_failed")
        if old is None and t.target_id == top.target_id:
            return Decision("per_request", reason="no_verified_page")
        return Decision("per_request", reason="different_bucket_or_page")

    @staticmethod
    def _child_decision(page: _Page, reload: bool = False) -> Decision:
        if page.state == "opening":
            return Decision("defer", page.page_id, page.target_id,
                            page.context_id, reason="await_page_open")
        return Decision("page_reload" if reload else "page_subresource",
                        page.page_id, page.target_id,
                        page.context_id, page.capability)

    def commit_open(self, top_target_id: str, page_id: str,
                    capability: str) -> bool:
        page = self.pages.get(top_target_id)
        if not page or page.page_id != page_id or page.state != "opening":
            return False
        if not capability:
            raise ValueError("missing page capability")
        page.state, page.capability = "live", capability
        return True

    def fail_open(self, top_target_id: str, page_id: str) -> bool:
        page = self.pages.get(top_target_id)
        if not page or page.page_id != page_id:
            return False
        page.state = "failed"
        return True

    def committed_main_url(self, session_id: str, frame_id: str, url: str) -> None:
        """Call on a committed top-level navigation, including redirects."""
        t = self.targets.get(session_id)
        if not t or t.kind != "page" or frame_id != t.main_frame_id:
            return
        page = self.pages.get(t.target_id)
        if page:
            try:
                page.main_url = canonical_main_url(url)
            except ValueError:
                pass

    def within_document(self, session_id: str, frame_id: str,
                        url: str) -> tuple[str, str] | None:
        """Close a changed-URL epoch; return (page_id, capability) if live.

        Sidecar must call daemon close with this capability and treat any
        failure as unresolved. A fragment-only change keeps the current page.
        The first request for the destination bucket opens a charged page.
        """
        t = self.targets.get(session_id)
        if not t or t.kind != "page" or frame_id != t.main_frame_id:
            return None
        page = self.pages.get(t.target_id)
        try:
            next_url = canonical_main_url(url)
        except ValueError:
            next_url = None
        if not page or next_url == page.main_url:
            return None
        self.pages.pop(t.target_id)
        if next_url:
            self.soft_epochs[t.target_id] = (next_url, page.bucket)
        else:
            self.soft_epochs.pop(t.target_id, None)
        return (page.page_id, page.capability) if page.capability else None

    def detach(self, session_id: str) -> tuple[str, str] | None:
        t = self.targets.pop(session_id, None)
        if not t:
            return None
        self.by_id.pop(t.target_id, None)
        for key in [k for k in self.redirects if k[0] == session_id]:
            self.redirects.pop(key, None)
        for key in [k for k in self.network_lineage if k[0] == session_id]:
            self.network_lineage.pop(key, None)
        if t.kind != "page":
            return None
        self.soft_epochs.pop(t.target_id, None)
        page = self.pages.pop(t.target_id, None)
        return (page.page_id, page.capability) if page and page.capability else None
