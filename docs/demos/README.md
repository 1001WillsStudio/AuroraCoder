# Cross-chat workflows

The recordings use the production desktop build and gateway, a scripted worker, and fictional deployment data in network-disabled Docker. The gateway performs the actual persistence, recovery, and source checks. Separate live OpenCode Go and GLM‑5.3 runs verified exact source links, a detached terminal job carried across chats, and Goal continuation after a reasoning-only response reached its output limit.

| Desktop recording | What to look for |
| --- | --- |
| [One Goal across chats](goal-across-chats.mp4) | Save two acceptance checks. Watch the worker finish them in different chats, reopen the Goal by ID, and follow its evidence to an original message. |
| [Resume after a gateway restart](resume-after-restart.mp4) | Load the already saved successor while its worker is unavailable. When the worker is ready, the same chat finishes and the saved direction appears once. |
| [Search and branch saved history](search-and-fork.mp4) | Paste two lines from a saved reply, open the exact source, then fork before a later user message. Reload the fork by its new chat ID. |
| [Pause and resume one Goal](pause-and-resume-goal.mp4) | Pause the current run after a handoff. The first proof stays visible, and the same Goal resumes and completes the second check. |
| [Read the original terminal result](original-terminal-result.mp4) | Run a package check once, then open its exact exit code and output in the successor chat. |
| [Keep an old direction in the draft](stale-goal-direction.mp4) | Pause and resume the Goal while a direction is in flight. The desktop keeps the direction in the old chat's draft. |

![Saved Goal with both original evidence links](goal-across-chats.jpg)

[Wait from the CLI through a gateway restart](cli-wait-after-restart.mp4) shows the actual installed CLI command, selected gateway HTTP log lines, and the final response. The same command signs in again with its configured password, continues waiting on the saved Goal, and exits successfully after both checks pass. The playback uses the synthetic release fixture.

## Reproduce in a running instance

1. Save two chats containing distinct short phrases. Search for each phrase in **All history** and open the matching original message. Paste consecutive lines from a single reply to find an exact multiline source.
2. In a separate chat, click **Find Goals across chats**, create a Goal with one named criterion per original phrase, and run it. Ask the agent to read and cite the first source before ending its first response, leaving the second check for the continuation. Open **Goal activity**, then reopen the Goal with **Stable Goal link**.
3. In a saved chat with at least two user messages, click the branch button on the later message. Reload the new chat and confirm that its transcript ends before the selected message. The branch and source share the current workspace files.
4. From the same gateway, use `aurora-coder goal status --goal GOAL_ID` to inspect the checks and `aurora-coder goal activity --goal GOAL_ID` to read the handoff history. Create or pause a Goal from the CLI and use its receipts to track submitted directions. [CLI usage](../../npm-package/README.md#manage-goals-from-the-terminal)
5. A desktop direction sent from a running Goal carries the Goal and run IDs from its stream. If the run ends or moves before admission, the desktop restores the direction and attachments to the draft. A retry after a lost response carries the same run, message and receipt.

An acknowledged direction can still confirm its original receipt after the accepting chat is removed while the Goal remains saved.

History search keeps newly saved top-level chats in their original workspace, even when gateway instances share a persistent history directory. Opening a saved chat directly still shows its transcript. Waiting continuations can be followed or cancelled in the workspace where their launches were saved. Older chats keep their existing history behavior.

The agent can search for literal multiline text from a report or traceback. The match stays within a single saved message, and its source link opens the original text with the saved line endings.

During a long Goal, the model receives a checkpoint reminder before the automatic context handoff. The next chat can use whatever observations and next step the model saved on that Goal.

`tests/test_published_continuation.py` interrupts the worker claim after the Goal owner moves and verifies recovery of the same successor with its evidence, saved options, and queued direction. `tests/test_goal_directory.py` covers an explicit resume before dispatch, including retrying a lost response and pausing the waiting successor. Offline Docker runs killed the gateway before claim and after dispatch, for both automatic handoff and explicit resume. Before claim, the same successor finished the Goal after restart. After dispatch, the Goal stayed paused and the worker received one request. `tests/test_saved_chat_fork.py` checks publication failures, receipt replay, and reuse of the saved fork after source deletion.

A Goal also stays eligible for recovery when its source stream finishes before the saved successor can be claimed.

```bash
python -m pytest -q tests/test_published_continuation.py tests/test_goal_directory.py tests/test_task_steering_receipts.py
```

[Terminal handoff example](TERMINAL_HANDOFF.md) shows how the gateway keeps a detached job handle available after the agent continues in a new chat.
