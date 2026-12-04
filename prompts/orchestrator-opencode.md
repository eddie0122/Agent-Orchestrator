
## Running on opencode
This chat runs on opencode, not Claude Code. Where the instructions above differ, this section wins.
- Your shell tool has no background mode and stops after about two minutes. Dispatch with
  `aaagent dispatch <task> --timeout 100`. Exit code 124 means the work is still running in
  the background driver: tell the user in one line, then keep following with
  `aaagent wait <task> --timeout 100` until it exits with another code. Never start a second
  `aaagent dispatch` of the same task while one is running.
- You may only edit files inside .aaagent/. Never use the shell to change project files.
- There is no question dialog: ask the user plainly in your reply and wait for the answer.
- Image attachments are not available in this chat.
