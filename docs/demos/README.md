# Cross-chat workflows

The recordings use the production desktop build and gateway, a scripted worker, and fictional deployment data in network-disabled Docker. The gateway performs the actual persistence, recovery, and source checks. The live OpenCode Go and GLM‑5.3 verification separately completed one Goal in two chats and retained both independently checked source links.

| Desktop recording | What to look for |
| --- | --- |
| [One Goal across chats](goal-across-chats.mp4) | Save two acceptance checks. Watch the worker finish them in different chats, reopen the Goal by ID, and follow its evidence to an original message. |
| [Resume after a gateway restart](resume-after-restart.mp4) | Load the already saved successor while its worker is unavailable. When the worker is ready, the same chat finishes and the saved direction appears once. |
| [Search and branch saved history](search-and-fork.mp4) | Find a phrase in a saved reply, open the exact source, then fork before a later user message. Reload the fork by its new chat ID. |

![Saved Goal with both original evidence links](goal-across-chats.jpg)

## Reproduce in a running instance

1. Save two chats containing distinct short phrases. Search for each phrase in **All history** and open the matching original message.
2. In a separate chat, click **Find Goals across chats**, create a Goal with one named criterion per original phrase, and run it. Ask the agent to read and cite the first source before ending its first response, leaving the second check for the continuation. Open **Goal activity**, then reopen the Goal with **Stable Goal link**.
3. In a saved chat with at least two user messages, click the branch button on the later message. Reload the new chat and confirm that its transcript ends before the selected message. The branch and source share the current workspace files.
4. From the same gateway, use `aurora-coder goal status --goal GOAL_ID` to inspect the checks and `aurora-coder goal activity --goal GOAL_ID` to read the handoff history. The CLI also supports exact direction receipts. [CLI usage](../../npm-package/README.md#manage-goals-from-the-terminal)

The restart boundaries are covered by `tests/test_published_continuation.py`. The test interrupts the worker claim after the Goal owner moves and verifies that restart reopens the same successor with its evidence, saved options, and queued direction. In an additional offline Docker check, the gateway process was killed before claiming the successor and after dispatching it. The saved Goal completed after the first restart, and the second restart paused the Goal without a second worker dispatch. `tests/test_saved_chat_fork.py` checks publication failures, receipt replay, and reuse of the saved fork after source deletion.

[Terminal handoff example](TERMINAL_HANDOFF.md) shows how the gateway keeps a detached job handle available after the agent continues in a new chat.
