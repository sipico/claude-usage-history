# Usage history

This repo collects the user's recorded Claude plan usage from their session logs. It only reads the logs.

## When the user asks for the usage figures of a session

1. Call only `mcp__usage__1`, at once. The tools find in the user's message which session to read.
2. Do what the last answer says:
   - `Next: 1 to 20`: call `mcp__usage__1` to `mcp__usage__20` once each, all at once, without text between the calls. Then repeat this step. Go on as long as the number of pages goes up.
   - `ALL DONE` or `failed`: go to step 3.
   - No answer, because calls timed out: call `mcp__usage__1` alone and repeat this step.
3. After `ALL DONE`, send the file that it names, if any, with `SendUserFile`. Reply with only that last answer, the whole line that starts with `ALL DONE` or `failed`, copied exactly.
