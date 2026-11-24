#!/usr/bin/env python3
# Refuses Bash commands that name work/ or voices/, which hold private stories and voices the deny rules can't guard
# from the shell. claude-work/ and claude-voices/ are the folders to use instead.
import json
import re
import sys

BEFORE = r"(?<![\w.-])"
PRIVATE_PATH_RE = re.compile(rf"{BEFORE}(?:work|voices)/")
PRIVATE_WORD_RE = re.compile(rf"{BEFORE}(?:\./)?(?:work|voices)(?=$|[\s;|&)])", re.MULTILINE)
QUOTED_RE = re.compile(r"\"[^\"]*\"|'[^']*'")


# The private folder a command names: as a path anywhere, or as a bare word outside quotes and heredocs, so prose like a
# commit message saying "the work" passes.
def named_folder(command: str) -> str | None:
    found = PRIVATE_PATH_RE.search(command) or PRIVATE_WORD_RE.search(QUOTED_RE.sub(" ", command.split("<<")[0]))
    return found.group(0) if found else None


def main():
    payload = json.load(sys.stdin)
    folder = named_folder(payload.get("tool_input", {}).get("command", ""))
    if folder:
        print(f"Blocked: this command names “{folder}”, which is private. Use claude-work/ or claude-voices/ instead.",
              file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
