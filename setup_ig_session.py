#!/usr/bin/env python3
"""Upload Instagram browser 'sessionid' directly to both GitHub repositories
as the IG_SESSION secret via `gh secret set` and trigger verification runs.

Does NOT make local requests to Instagram (avoids corporate VPN/SSL blocks);
GitHub Actions verifies the session directly in the cloud.
"""
import os
import shutil
import subprocess
import sys
import urllib.parse

REPOS = [
    "JibrilAbdulkadir14/youtubers-auto-saver",
    "JibrilAbdulkadir14/wtj-collections",
]


def find_gh() -> str:
    gh_path = shutil.which("gh")
    if gh_path:
        return gh_path
    fallback = r"C:\Program Files\GitHub CLI\gh.exe"
    if os.path.exists(fallback):
        return fallback
    sys.exit("Error: GitHub CLI (gh.exe) was not found.")


def clean_sessionid(raw: str) -> str:
    val = raw.strip().strip('"').strip("'")
    if val.lower().startswith("sessionid="):
        val = val.split("=", 1)[1].strip()
    if val.startswith("{"):
        return val
    return urllib.parse.unquote(val)


def read_clipboard() -> str:
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return (res.stdout or "").strip()


def looks_valid(val: str) -> bool:
    cleaned = clean_sessionid(val)
    if cleaned.startswith("{") and cleaned.endswith("}"):
        return True
    return len(cleaned) > 30 and cleaned[0].isdigit() and not any(c.isspace() for c in cleaned)


def get_session_value() -> str:
    clip = read_clipboard()
    if looks_valid(clip):
        ans = input("\nFound a valid Instagram sessionid on your clipboard! Upload it now? [Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            return clean_sessionid(clip)

    print("\nCopy your 'sessionid' cookie from https://www.instagram.com (F12 -> Application -> Cookies),")
    raw = input("then paste it here and press Enter: ")
    cleaned = clean_sessionid(raw)
    if not looks_valid(cleaned):
        sys.exit(
            "Error: That value doesn't look like an Instagram sessionid "
            "(it should start with digits and be >30 characters long)."
        )
    return cleaned


def upload_to_github(session_val: str) -> None:
    gh = find_gh()
    ig_user = os.environ.get("IG_USERNAME", "").strip()
    for repo in REPOS:
        print(f"Uploading IG_SESSION secret to {repo}...")
        subprocess.run(
            [gh, "secret", "set", "IG_SESSION", "-R", repo],
            input=session_val,
            text=True,
            check=True,
        )
        if ig_user:
            subprocess.run(
                [gh, "secret", "set", "IG_USERNAME", "-R", repo, "--body", ig_user],
                check=True,
            )

    print("Setting WTJ_INSTAGRAM_ENABLED=true on wtj-collections...")
    subprocess.run(
        [gh, "variable", "set", "WTJ_INSTAGRAM_ENABLED", "--body", "true", "-R", "JibrilAbdulkadir14/wtj-collections"],
        check=True,
    )

    print("Triggering lightweight login verification on youtubers-auto-saver...")
    subprocess.run([gh, "workflow", "run", "login-test.yml", "-R", "JibrilAbdulkadir14/youtubers-auto-saver"], check=True)
    print(
        "\nSUCCESS! IG_SESSION is now saved in both GitHub repos. "
        "(Both full syncs are staggered on schedule so they never run concurrently.)"
    )


if __name__ == "__main__":
    upload_to_github(get_session_value())
