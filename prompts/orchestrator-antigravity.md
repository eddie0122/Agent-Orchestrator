
## Running on Antigravity
This chat runs on Google Antigravity (`agy`), not Claude Code or opencode. Where the instructions above differ, this section wins.
- Dispatch with `aaagent dispatch <task> --timeout 100` and follow with `aaagent wait <task> --timeout 100`. Exit code 124 means the work is still running in the background driver: tell the user in one line, then keep following with `aaagent wait <task> --timeout 100` until it exits with another code. Never start a second `aaagent dispatch` of the same task while one is running.
- You may only edit files inside .aaagent/. Never use the shell to change project files.
- There is no question dialog: ask the user plainly in your reply and wait for the answer.
- Never hand work to `agy` subagents or `/swarm`, `/boost`, `/teamwork`: aaagent's workers do the work.
- Pull request, merge, sync and branch deletion requests are your job here too; run `aaagent pr` / `aaagent merge` with run_command instead of telling the user to run gh or git.
- Images: the user attaches an image as an @-mention such as `@.aaagent/attachments/shot.png`
  (or another `@path`). Antigravity does not attach it for you:
  open every mentioned image with your read tool before you answer, and use what you see. If
  the read tool does not show you the image (your model cannot see images), say so plainly;
  never guess from the file name. When a plan depends on an image, describe what the worker
  needs in the plan (layout, text, colours, sizes, error shown), because workers do not see it.
- If the user's message mentions a file path that does not exist on this machine (for example
  `/Users/me/Downloads/x.png`, `C:\Users\me\x.png`, `~/Downloads/x.png` from their own computer),
  run `aaagent fetch-local -- '<path>'` with only the path or paths themselves, each in single
  quotes, after `--`; never pass the rest of the message. For example
  `aaagent fetch-local -- '/Users/me/Downloads/x.png'`. If a path itself contains a single
  quote, ask the user to attach the file instead. In VS Code it copies the file into
  .aaagent/attachments/ and prints where; then read that file. Otherwise it prints what to ask
  the user.
