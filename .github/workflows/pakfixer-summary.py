import json, os, re, subprocess
from pathlib import Path

out_path = os.environ["PAKFIXER_OUT"]
summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
existing_path = os.environ.get("EXISTING_COMMENTS", "")
packages = os.environ.get("PACKAGES", "")
status = int(os.environ.get("STATUS", "0"))
base = os.environ.get("BASE_SHA", "")
sha = os.environ.get("HEAD_SHA", "")
workspace = os.environ.get("GITHUB_WORKSPACE", "")

existing = set()
if existing_path and os.path.exists(existing_path):
    with open(existing_path, encoding="utf-8") as f:
        try:
            for c in json.load(f):
                existing.add((
                    c.get("path", ""),
                    str(c.get("line", "")),
                    c.get("body", ""),
                ))
        except json.JSONDecodeError:
            pass

existing_reviews = set()
reviews_path = os.environ.get("EXISTING_REVIEWS", "")
if reviews_path and os.path.exists(reviews_path):
    with open(reviews_path, encoding="utf-8") as f:
        try:
            for r in json.load(f):
                if r.get("body"):
                    existing_reviews.add(r["body"])
        except json.JSONDecodeError:
            pass

# Map a pakfixer-reported path to a repository-relative path.
root = Path(workspace).resolve() if workspace else Path.cwd()

def repo_relative(path):
    if not path:
        return ""
    try:
        return Path(path).resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return ""

# New-side lines in the PR diff, including context lines: the only
# lines GitHub accepts inline review comments on.
commentable = set()
if base and sha:
    diff = subprocess.run(
        [
            "git", "-c", "core.quotePath=false", "diff",
            "--no-color", "--unified=3", f"{base}...{sha}",
        ],
        capture_output=True, text=True, check=False,
    )
    if diff.returncode == 0:
        cur_file = ""
        new_line = 0
        in_hunk = False
        for dl in diff.stdout.splitlines():
            if dl.startswith("diff --git "):
                cur_file = ""
                in_hunk = False
            elif not in_hunk and dl.startswith("+++ "):
                path = dl[4:]
                if path.startswith("b/"):
                    path = path[2:]
                cur_file = "" if path == "/dev/null" else path
            elif dl.startswith("@@ "):
                m = re.match(
                    r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", dl
                )
                if m and cur_file:
                    in_hunk = True
                    new_line = int(m.group(1))
            elif in_hunk and cur_file and dl.startswith("+"):
                commentable.add((cur_file, new_line))
                new_line += 1
            elif in_hunk and cur_file and dl.startswith(" "):
                commentable.add((cur_file, new_line))
                new_line += 1

# Output format: "Checking [n/m] <section>/<name>" headers,
# "error:"/"warn:" findings, and indented "note:"/"-->" annotations.
findings = []
pkg = ""
cur = None

def flush():
    global cur
    if cur is not None:
        findings.append(cur)
        cur = None

with open(out_path, encoding="utf-8", errors="replace") as f:
    for raw in f:
        line = raw.rstrip("\n")
        m = re.match(r"^ *Checking \[\d+/\d+\] (.*)$", line)
        if m:
            flush()
            pkg = m.group(1)
            continue
        if re.match(r"^ *Finished ", line):
            flush()
            pkg = ""
            continue
        m = re.match(r"^(error|warn): +(.*)$", line)
        if m:
            flush()
            cur = {
                "level": "error" if m.group(1) == "error" else "warning",
                "pkg": pkg,
                "file": "",
                "line": "",
                "msg": m.group(2),
                "notes": [],
            }
            continue
        if cur is not None:
            m = re.match(r"^ +--> (.*)$", line)
            if m:
                loc = m.group(1)
                parts = loc.split(":")
                if len(parts) >= 2 and re.match(r"^\d+$", parts[1]):
                    cur["file"] = parts[0]
                    cur["line"] = parts[1]
                elif parts:
                    cur["file"] = parts[0]
                cur["notes"].append("--> " + loc)
                continue
            if line.startswith(" "):
                cur["notes"].append(line.strip())
                continue
flush()

errors = sum(1 for f in findings if f["level"] == "error")
warns = sum(1 for f in findings if f["level"] == "warning")

# Job summary
lines = []
lines.append("## PakFixer results")
lines.append("")
lines.append(f"- Packages checked: {packages}")
lines.append(f"- Errors: {errors}, warnings: {warns}")
if status != 0:
    lines.append(
        f"- pakfixer itself exited with status {status} (see the job log)"
    )
lines.append("")
if findings:
    lines.append("<details><summary>Findings, grouped by package</summary>")
    lines.append("")
    lines.append("```")
    last = None
    for f in findings:
        if f["pkg"] != last:
            lines.append("")
            lines.append(f"**{f['pkg'] or '(unknown package)'}**")
            lines.append("")
            last = f["pkg"]
        lines.append(f"- `{f['level']}`: {f['msg']}")
        for note in f["notes"]:
            lines.append(f"  - {note}")
    lines.append("```")
    lines.append("</details>")
elif status != 0:
    lines.append(f"pakfixer exited with status {status}:")
    lines.append("")
    lines.append("```")
    with open(out_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("Error: "):
                lines.append(line.rstrip("\n"))
    lines.append("```")
else:
    lines.append("No errors or warnings.")
lines.append("")

if summary_path:
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

# Comment on lines in the PR diff; other findings go in the review
# body. Skip comments already posted by earlier runs.
comments = []
fallback = []
for f in findings:
    rel = repo_relative(f["file"])
    body = f"**pakfixer ({f['level']})**: {f['msg']}"
    if f["notes"]:
        body += "\n\n" + "\n".join(f["notes"])
    line = None
    if f["line"]:
        try:
            line = int(f["line"])
        except ValueError:
            line = None
    if rel and line:
        try:
            n_lines = sum(
                1
                for _ in open(
                    rel, encoding="utf-8", errors="replace"
                )
            )
            line = min(line, max(n_lines, 1))
        except OSError:
            pass
    if rel and line and (rel, line) in commentable:
        if (rel, str(line), body) in existing:
            continue
        comments.append({
            "path": rel,
            "line": line,
            "side": "RIGHT",
            "body": body,
        })
    else:
        loc = rel or f["file"] or "(no file)"
        if line:
            loc += f":{line}"
        fallback.append(f"- `{loc}`: {f['msg']}")

body_lines = [
    f"PakFixer found {errors} error(s) and {warns} warning(s) "
    "on the packages modified by this pull request."
]
if fallback:
    body_lines.append("")
    body_lines.append("Findings not attached to changed lines:")
    body_lines.extend(fallback)
review_body = "\n".join(body_lines)

# Skip an unchanged body-only review.
post_body = review_body
if not comments and review_body in existing_reviews:
    post_body = ""

with open(
    os.environ.get("REVIEW_JSON", "/tmp/pakfixer-review.json"),
    "w",
    encoding="utf-8",
) as f:
    json.dump(
        {
            "commit_id": sha,
            "event": "COMMENT",
            "body": post_body,
            "comments": comments,
        },
        f,
        ensure_ascii=False,
    )

print(f"{len(comments)} review comment(s) to post")
