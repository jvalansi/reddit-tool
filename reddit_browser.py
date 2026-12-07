"""
Reddit through the logged-in Chrome that reddit-browser.service keeps running on display :99 (CDP on 127.0.0.1:9222,
profile ~/.reddit-login). Reddit answers this server's scripted requests (curl, RSS, rdt-cli, the Webshare proxy) with
403 but serves the real browser, so requests run as fetch() inside a reddit.com tab: same cookies, same fingerprint.
Every project on the server that reads Reddit should import it (or run its CLI) instead of fetching on its own.

What works from here (checked 2026-12-07): /r/<sub>.json (the hot listing), /r/<sub>/top.json, /r/popular.json,
/r/<sub>/about.json, a post's /comments/<id>.json, /api/me.json, and the HTML search page. /r/<sub>/hot.json,
/new.json, /rising.json, search.json, search.rss, /by_id and /api/info answer 403 (or 404), so search reads post ids
off the search page and fetches each post's JSON.

Reddit's x-ratelimit headers (checked 2026-11-25) give the account two budgets per 10 minutes: 100 .json requests and
600 others (a search page spends ~12). Past them requests fail, so a Session waits for the reset when one runs low.

If the session expires, log in again over VNC (steps in ~/validation-tool/phase0/README.md).

CLI (any Python with playwright, e.g. ~/miniconda3/bin/python), JSON on stdout:
  reddit_browser.py listing /r/technology.json?limit=25
  reddit_browser.py search QUERY [--sub NAME] [--sort top|new|relevance|hot|comments] [--t all|year|month|week|day] [-n 25]
  reddit_browser.py check     # exit 1 with the reason when logged out or listings fail (weekly cron)
"""

import fcntl
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

CDP = "http://127.0.0.1:9222"
UNKNOWN = "unknown"  # submitted, but not seen in the thread afterwards: may or may not have posted
DELAY = 0.5  # seconds between requests: one logged-in account, keep it human-paced
RESERVE = {"json": 5, "page": 40}  # wait for the rate-limit reset below this many requests left
CONNECT_TIMEOUT = 60  # seconds; Chrome that lost processes to the OOM killer accepts the connection and never answers

def normalize(text):
    """Letters and digits only, markdown links reduced to their text and URLs dropped: the same for a reply's
    markdown source and for the comment as Reddit renders it."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"[\W_]+", "", re.sub(r"https?://\S+", "", text))


_FETCH = """async ([u, opts]) => {
  const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 30000);  // evaluate() has no timeout
  try {
    const r = await fetch(u, Object.assign({credentials: 'include', signal: ctl.signal}, opts || {}));
    return [r.status, await r.text()];
  } finally { clearTimeout(timer); }
}"""


def budget(url):
    """Which of Reddit's two rate limits a request counts against, or None for other sites."""
    u = urllib.parse.urlsplit(url)
    if u.hostname != "www.reddit.com":
        return None
    return "json" if u.path.endswith(".json") else "page"


LOCK = "/tmp/reddit-browser-sessions.lock"  # held shared by every Session; a restart needs it exclusively


def available():
    try:
        urllib.request.urlopen(CDP + "/json/version", timeout=3)
        return True
    except Exception:
        return False


class Session:
    """One tab in the logged-in browser. Use as a context manager."""

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._lock = open(LOCK, "a")
        fcntl.flock(self._lock, fcntl.LOCK_SH)
        self._pw = sync_playwright().start()
        self.limits = {}
        try:
            self.page = self._connect().contexts[0].new_page()
            self.page.on("response", self._note_limit)
            self.page.goto("https://www.reddit.com/", wait_until="domcontentloaded")
        except Exception:
            self._pw.stop()  # __exit__ doesn't run when __enter__ raises
            self._lock.close()
            raise
        return self

    def _connect(self):
        from playwright.sync_api import TimeoutError
        connect = lambda: self._pw.chromium.connect_over_cdp(CDP, timeout=CONNECT_TIMEOUT * 1000)
        try:
            return connect()
        except TimeoutError:  # hung: it doesn't recover by itself
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise TimeoutError("browser didn't answer; not restarted because another session is using it") from None
            print("reddit browser hung, restarting it", file=sys.stderr)
            subprocess.run(["sudo", "-n", "systemctl", "restart", "reddit-browser"], check=True, timeout=120)
            for _ in range(30):
                time.sleep(2)
                if available():
                    break
            fcntl.flock(self._lock, fcntl.LOCK_SH)
            return connect()

    def _note_limit(self, resp):
        """Remember (requests left, time of reset) from a response's rate-limit headers."""
        kind, h = budget(resp.url), resp.headers
        try:
            if kind:
                left, reset = float(h["x-ratelimit-remaining"]), time.time() + min(float(h["x-ratelimit-reset"]), 600)
                old = self.limits.get(kind)
                if old and reset - old[1] < 60:  # same 10-minute window: responses can arrive out of order
                    left, reset = min(left, old[0]), min(reset, old[1])
                self.limits[kind] = left, reset
        except (KeyError, ValueError):
            pass  # not every response carries them

    def _pace(self, kind):
        """The pause before each request, or until the rate limit resets when it's nearly spent."""
        self.page.wait_for_timeout(DELAY * 1000)  # not time.sleep, which leaves responses unread and the counts stale
        left, reset = self.limits.get(kind, (None, 0))
        if left is not None and left < RESERVE[kind]:
            wait = reset - time.time() + 2
            if wait > 0:
                print(f"reddit {kind} rate limit: waiting {wait:.0f}s", file=sys.stderr)
                self.page.wait_for_timeout(wait * 1000)
            self.limits.pop(kind, None)

    def __exit__(self, *exc):
        try:
            self.page.close()
        finally:
            self._pw.stop()
            self._lock.close()

    def get_json(self, path):
        import json
        self._pace("json")
        # A failed goto leaves the tab on Chrome's error page. Asked of the tab itself: page.url is only updated by
        # events, which aren't processed during time.sleep, so right after a failed goto it's still the old address.
        if not self.page.evaluate("location.href").startswith("https://www.reddit.com/"):
            self.page.goto("https://www.reddit.com/", wait_until="domcontentloaded")
        status, text = self.page.evaluate(_FETCH, [path, None])
        if status == 429:  # spent by an earlier session or another project: wait for the reset, try once more
            self.limits["json"] = 0, self.limits.get("json", (0, time.time() + 60))[1]
            self._pace("json")
            status, text = self.page.evaluate(_FETCH, [path, None])
        if status != 200:
            raise RuntimeError(f"reddit {status} for {path}")
        return json.loads(text)

    def listing(self, path):
        """children of a listing endpoint, e.g. /r/x/top.json?t=year&limit=100"""
        return self.get_json(path)["data"]["children"]

    def search(self, sub, query, n=25, skip=(), sort="top", t="all"):
        """Posts in r/<sub> (sub=None: all of Reddit) matching query, as listing children (search.json is blocked).
        Post ids in skip aren't fetched (each post is one request)."""
        where = f"r/{sub}/" if sub else ""
        url = f"https://www.reddit.com/{where}search/?" + urllib.parse.urlencode({"q": query, "sort": sort, "t": t})
        self._pace("page")
        resp = self.page.goto(url, wait_until="domcontentloaded")
        if resp and resp.status != 200:
            raise RuntimeError(f"reddit {resp.status} for search page")
        if self.page.locator('a[href*="/login"]').count() and not self.username():
            raise RuntimeError("logged out")
        ids, stale = [], 0
        want = n + 10  # spare ids: ads, other subreddits' fill-ins and deleted posts are dropped below
        while len(ids) < want and stale < 2:  # results load as the page scrolls
            self.page.wait_for_timeout(2000)
            hrefs = self.page.eval_on_selector_all('a[data-testid="post-title"]',  # result titles only, not sidebar
                                                   "els => els.map(e => e.getAttribute('href'))")
            found = list(dict.fromkeys(m.group(1) for h in hrefs if (m := re.search(r"/comments/([a-z0-9]+)/", h or ""))))
            stale = stale + 1 if len(found) == len(ids) else 0
            ids = found
            self.page.mouse.wheel(0, 4000)
        out, failed = [], []
        for pid in ids:
            if len(out) >= n:
                break
            if pid in skip:
                continue
            try:
                post = self.get_json(f"/comments/{pid}.json?limit=1")[0]["data"]["children"][0]
            except Exception as e:
                failed.append(e)  # a deleted or removed post; several all failing means the session is blocked
                continue
            if not sub or post["data"].get("subreddit", "").lower() == sub.lower():  # not ads or site-wide fill-ins
                out.append(post)
        if len(failed) > 1 and not out:
            raise RuntimeError(f"every post fetch failed ({failed[-1]})")
        return out

    def username(self):
        return (self.get_json("/api/me.json").get("data") or {}).get("name")

    def comment(self, post_id, text, submit=True):
        """Comment on post <post_id> through the page's own comment box (the /api/comment endpoint answers 403 here).
        Returns None once the comment is seen on the post under this account, UNKNOWN if it was submitted but not
        seen, else an error string (nothing was submitted). submit=False fills the box and stops (for testing)."""
        snippet = normalize(text)[:50]
        if len(snippet) < 15:
            return "reply too short to verify after posting"
        me = self.username()
        if not me:
            return "not logged in: log in again over VNC"
        time.sleep(DELAY)
        self.page.goto(f"https://www.reddit.com/comments/{post_id}/", wait_until="domcontentloaded")
        self.page.wait_for_timeout(5000)
        host = self.page.locator("comment-composer-host").first
        if not host.count():
            return "no comment box (archived, locked or removed post)"
        host.locator("faceplate-textarea-input").first.click()
        self.page.wait_for_timeout(1500)
        box = host.locator('div[contenteditable="true"]').first
        if not box.count():
            return "comment box didn't open"
        box.click()
        self.page.keyboard.press("Control+A")  # Reddit may restore a saved draft into the box
        self.page.keyboard.press("Backspace")
        self.page.keyboard.insert_text(text)
        if not submit:
            return None
        matching = lambda: sum(snippet in normalize(mine.nth(i).inner_text())
                               for mine in [self.page.locator(f'shreddit-comment[author="{me}"]')] for i in range(mine.count()))
        before = matching()  # an earlier comment of ours with the same opening isn't proof this one posted
        seen = lambda: matching() > before
        try:
            host.locator('button[slot="submit-button"]').first.click()
            for _ in range(10):  # first on the same page, so a slow submit isn't cut off by navigating away
                self.page.wait_for_timeout(2000)
                if seen():
                    return None
            for _ in range(3):  # then the thread reloaded, newest first
                self.page.goto(f"https://www.reddit.com/comments/{post_id}/?sort=new", wait_until="domcontentloaded")
                self.page.wait_for_timeout(4000)
                if seen():
                    return None
        except Exception:
            pass  # from the click on: whether it posted is unknown
        return UNKNOWN


def check():
    """Why the browser can't read Reddit right now, or None when it can."""
    if not available():
        return "reddit-browser.service isn't answering on " + CDP
    try:
        with Session() as s:
            if not s.username():
                return "logged out: log in again over VNC"
            if not s.listing("/r/popular.json?limit=5") or not s.listing("/r/technology.json?limit=5"):
                return "listings came back empty"
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


def main():
    import argparse
    import json
    ap = argparse.ArgumentParser(description="Read Reddit through the logged-in browser.")
    cmd = ap.add_subparsers(dest="cmd", required=True)
    cmd.add_parser("listing").add_argument("path", help="e.g. /r/technology.json?limit=25")
    se = cmd.add_parser("search")
    se.add_argument("query")
    se.add_argument("--sub")
    se.add_argument("--sort", default="top", choices=["top", "new", "relevance", "hot", "comments"])
    se.add_argument("--t", default="all", choices=["all", "year", "month", "week", "day", "hour"])
    se.add_argument("-n", type=int, default=25)
    cmd.add_parser("check")
    a = ap.parse_args()
    if a.cmd == "check":
        why = check()
        print(why or "ok")
        sys.exit(1 if why else 0)
    with Session() as s:
        out = s.listing(a.path) if a.cmd == "listing" else s.search(a.sub, a.query, a.n, sort=a.sort, t=a.t)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
