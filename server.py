#!/usr/bin/env python3
import argparse
import getpass
import http.server
import json
import os
import sys

import requests

GITHUB_API = "https://api.github.com"
GITHUB_HEADERS = {
    "Accept": "application/vnd.github.v3+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


def github_headers(token):
    return {**GITHUB_HEADERS, "Authorization": f"Bearer {token}"}


def github_auth_error(resp):
    message = "Authentication failed — check your token"
    try:
        detail = resp.json().get("message")
        if detail:
            message = f"{message}: {detail}"
    except ValueError:
        pass

    required = resp.headers.get("X-Accepted-GitHub-Permissions")
    if required:
        message += f"\n\nRequired token permissions: {required}"

    if "Resource not accessible by personal access token" in message:
        message += (
            "\n\nFor openshift/release, use a fine-grained PAT with repository access to"
            " openshift/release and these permissions:\n"
            "  • Pull requests: Read\n"
            "  • Issues: Read and write\n"
            "  • Metadata: Read (added automatically)\n"
            "Or a classic PAT with the 'public_repo' scope."
        )

    sso = resp.headers.get("X-GitHub-SSO")
    if sso:
        message += (
            f"\n\nSSO required for this org. Authorize your token at: {sso.split('url=')[-1]}"
            if "url=" in sso
            else f"\n\nSSO authorization required ({sso})"
        )
    return message

HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<head><title>PR Comment Tool</title></head>
<body style="font-family:sans-serif;max-width:500px;margin:40px auto;padding:0 16px;">
  <h2>PR Comment Tool</h2>
  <p style="color:#555;">Repo: <strong>{repo}</strong></p>
  <form id="pr-form">
    <label>PR Number:<br>
      <input type="number" name="pr_number" placeholder="12345" required
             style="width:100%;padding:6px;margin:4px 0 12px;box-sizing:border-box;">
    </label>
    <button type="submit" style="padding:8px 20px;">Add Comment</button>
  </form>
  <pre id="result" style="margin-top:20px;background:#f4f4f4;padding:12px;
       display:none;white-space:pre-wrap;border-radius:4px;"></pre>
  <script>
    document.getElementById("pr-form").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const btn = e.target.querySelector("button");
      btn.disabled = true;
      btn.textContent = "Working...";
      const el = document.getElementById("result");
      el.style.display = "none";
      try {{
        const fd = new FormData(e.target);
        const res = await fetch("/api/comment", {{
          method: "POST",
          headers: {{"Content-Type": "application/json"}},
          body: JSON.stringify({{pr_number: fd.get("pr_number")}})
        }});
        const data = await res.json();
        el.style.display = "block";
        el.style.color = data.status === "error" ? "#c00" : "#333";
        el.textContent = JSON.stringify(data, null, 2);
      }} catch (err) {{
        el.style.display = "block";
        el.style.color = "#c00";
        el.textContent = "Request failed: " + err.message;
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Add Comment";
      }}
    }});
  </script>
</body>
</html>"""


def load_config():
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    try:
        with open(config_path) as f:
            config = json.load(f)
    except FileNotFoundError:
        sys.exit(f"Error: config.json not found at {config_path}")
    except json.JSONDecodeError as e:
        sys.exit(f"Error: invalid config.json — {e}")

    for key in ("repository", "label", "comment"):
        if key not in config or not config[key].strip():
            sys.exit(f"Error: config.json missing required field '{key}'")

    return config


def load_token():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token
    token = getpass.getpass("GitHub personal access token: ").strip()
    if not token:
        sys.exit("Error: a GitHub token is required (set GITHUB_TOKEN or enter at prompt)")
    return token


def check_github_response(resp, context):
    if resp.status_code == 401:
        sys.exit(f"Error: {github_auth_error(resp)} ({context})")
    if resp.status_code == 403:
        sys.exit(f"Error: {github_auth_error(resp)} ({context})")
    if resp.status_code != 200:
        sys.exit(f"Error: GitHub returned {resp.status_code} while {context}")


def verify_token(token, repo):
    try:
        user_resp = requests.get(
            f"{GITHUB_API}/user",
            headers=github_headers(token),
            timeout=15,
        )
    except requests.RequestException as e:
        sys.exit(f"Error: could not reach GitHub API — {e}")

    check_github_response(user_resp, "verifying token")
    user = user_resp.json().get("login", "unknown")
    print(f"Authenticated as {user}")

    try:
        repo_resp = requests.get(
            f"{GITHUB_API}/repos/{repo}",
            headers=github_headers(token),
            timeout=15,
        )
    except requests.RequestException as e:
        sys.exit(f"Error: could not reach GitHub API — {e}")

    check_github_response(repo_resp, f"checking access to {repo}")
    print(f"Repo access OK: {repo}")


def process_pr(repo, pr_number, token):
    try:
        pr_resp = requests.get(
            f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}",
            headers=github_headers(token),
            timeout=15,
        )
    except requests.RequestException as e:
        return 502, {"status": "error", "message": f"GitHub API error: {e}"}

    if pr_resp.status_code == 404:
        return 404, {"status": "error", "message": f"PR #{pr_number} not found in {repo}"}
    if pr_resp.status_code == 401:
        return 502, {"status": "error", "message": github_auth_error(pr_resp)}
    if pr_resp.status_code == 403:
        return 502, {"status": "error", "message": github_auth_error(pr_resp)}
    if pr_resp.status_code != 200:
        return 502, {"status": "error", "message": f"GitHub returned {pr_resp.status_code}"}

    pr_data = pr_resp.json()

    if pr_data.get("state") != "open":
        return 200, {"status": "skipped", "reason": f"PR #{pr_number} is not open (state: {pr_data.get('state')})"}

    label_names = [l["name"] for l in pr_data.get("labels", [])]
    return repo, pr_number, pr_data, label_names


def post_comment(repo, pr_number, label_names, comment, label, token):
    if label in label_names:
        return 200, {"status": "skipped", "reason": f"PR #{pr_number} already has label '{label}'"}

    try:
        comment_resp = requests.post(
            f"{GITHUB_API}/repos/{repo}/issues/{pr_number}/comments",
            headers=github_headers(token),
            json={"body": comment},
            timeout=15,
        )
    except requests.RequestException as e:
        return 502, {"status": "error", "message": f"GitHub API error: {e}"}

    if comment_resp.status_code == 201:
        return 200, {
            "status": "success",
            "message": f"Comment added to PR #{pr_number}",
            "comment_url": comment_resp.json().get("html_url", ""),
        }
    if comment_resp.status_code in (401, 403):
        return 502, {"status": "error", "message": github_auth_error(comment_resp)}

    return 502, {"status": "error", "message": f"Failed to post comment — GitHub returned {comment_resp.status_code}"}


class PRCommentServer(http.server.HTTPServer):
    def __init__(self, addr, handler, token, config):
        super().__init__(addr, handler)
        self.token = token
        self.config = config


class PRCommentHandler(http.server.BaseHTTPRequestHandler):
    def _send_json(self, status_code, data):
        body = json.dumps(data).encode()
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/":
            self.send_error(404)
            return
        html = HTML_TEMPLATE.format(repo=self.server.config["repository"]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def do_POST(self):
        if self.path != "/api/comment":
            self.send_error(404)
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)
            data = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            self._send_json(400, {"status": "error", "message": "Invalid JSON body"})
            return

        pr_number = data.get("pr_number")
        if pr_number is None:
            self._send_json(400, {"status": "error", "message": "Missing 'pr_number'"})
            return

        try:
            pr_number = int(pr_number)
        except (ValueError, TypeError):
            self._send_json(400, {"status": "error", "message": "'pr_number' must be an integer"})
            return

        config = self.server.config
        repo = config["repository"]
        token = self.server.token

        result = process_pr(repo, pr_number, token)
        if isinstance(result, tuple) and len(result) == 2:
            self._send_json(result[0], result[1])
            return

        repo, pr_number, pr_data, label_names = result
        status_code, body = post_comment(repo, pr_number, label_names, config["comment"], config["label"], token)
        self._send_json(status_code, body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PR Comment Server")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    config = load_config()
    repo = config["repository"]
    print(f"Configured for repo: {repo}")

    token = load_token()
    verify_token(token, repo)

    server = PRCommentServer(("0.0.0.0", args.port), PRCommentHandler, token, config)
    print(f"Server running on http://127.0.0.1:{args.port}")
    

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()
