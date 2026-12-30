# The live test

This plays a few recordings of your voice to Google's real voice model, and measures how it answers: how soon, whether it cuts you short, whether it stays silent to a television, and what Google counts. The figures set the robot's voice settings.

You need a Windows PC with a microphone, this repository on it with [uv](https://docs.astral.sh/uv/), and a Google account. Nothing is deployed, and no other server or Docker runs. About **15 minutes of yours**, and an hour and a half in which the PC works alone.

Each command runs in PowerShell, in the repository's folder. `D:\live-test` stands for a new folder of yours, outside the repository: step 1 makes it. The first command also fetches Python and the packages, which can take some minutes.

## The steps

1. **Record the clips** (about 8 minutes, in a quiet room, with your phone at hand):

   ```powershell
   uv run python -m tools.live_test record D:\live-test
   ```

   It shows eight sentences, one at a time. Press Enter, wait a moment, say it, wait a moment, press Enter. It tells you at once when a recording is no good, and asks again. For the ninth recording, your phone plays the news. Say nothing private in them: without billing, Google may use what it hears to improve its products.

2. **Get the key** (about 3 minutes): open <https://aistudio.google.com/apikey>, sign in, accept the terms, and copy the key that Google made for you, or make one there. Leave billing off. Open `D:\live-test\key.txt`, which step 1 made, paste the key, save. Show it to nobody.

3. **Run the test** (1 minute, then leave it, about an hour and a half):

   ```powershell
   uv run python -m tools.live_test run D:\live-test
   ```

   It says what is left, how long that takes and what it costs, and waits for Enter. The first 25 minutes are conversations; then it waits an hour to see how Google ends a long one. Leave the PC on, its lid open and online. **Ctrl+C** stops it at any time, and the same command goes on from there.

4. **Read two pages of Google's** (about 3 minutes, a day later, since their graphs come late), for the project of your key. The first section of `D:\live-test\report.md` says which numbers. Note them, or take a picture of each page, but not in that file, which the tool writes anew:
   - <https://aistudio.google.com/usage>: the tokens of the day of the test, for each model;
   - <https://aistudio.google.com/rate-limit>: the tokens a minute of the model, their peak and their limit.

5. **Send the report,** `D:\live-test\report.md`, **and those numbers along with it.** It holds figures alone, and none of your words.

6. **Delete the recordings,** once the report has been read and asks for nothing more, and the logs, which hold what you said:

   ```powershell
   uv run python -m tools.live_test delete D:\live-test
   ```

   The report and the key stay. To end the key too, delete it on the page of step 2.

## When something goes wrong

- **It says that something is missing:** it names what, and has changed nothing.
- **There is no live test in the folder:** its name is mistyped, or step 1 was never done there. The tool touches no folder but one that it made or marked itself, with `live-test.txt`.
- **It is already at work in the folder:** another window runs it. One at a time.
- **Google opened no conversation:** the key is wrong, or the PC is offline. A new key can take a minute to work. If the network drops in the middle, the tool goes on by itself a minute later, and stops only after six conversations in a row that did not open: the same command then holds what is left.
- **Google's quota ran out:** run the same command again later. What was answered is not asked again.
- **A conversation broke off:** the same command holds it again, and nothing else.
- **A clip is bad,** `pause` for example. This records it again, and `run` then holds again the conversations that play it:

  ```powershell
  uv run python -m tools.live_test record D:\live-test --again pause
  ```

- **A step is to be asked again,** `over` for example, or `all`:

  ```powershell
  uv run python -m tools.live_test run D:\live-test --again over
  ```

## What it costs

At Google's list prices about $1.70 in all, and nothing without billing. It stops at `most` in [live_test.toml](live_test.toml), three dollars, of all that the folder's logs say was taken, and waits by itself where the free tier's tokens a minute would run out. One step passes them on purpose, to see what Google does.

## How it works

Each conversation goes through the cloud's own engine (`src/ai_cloud/conversation/adapters/gemini.py`), with its settings in `config/base.toml`, but for what a variant in `live_test.toml` changes: the detection, automatic or manual, and the silence that ends a speech. A tap on Google's SDK logs each message as it comes, with its time. The clips are played at their real pace, with silence between them.

| Step | What it asks | Held |
|---|---|---|
| `talk` | Three questions, one with a pause for thought, and a goodbye | 3 variants, 3 times |
| `others` | A remark to someone else, the television, then a question | 2 variants, 3 times |
| `over` | A long answer that is cut into, one that is stopped, one that is left | 2 variants, 3 times |
| `resumed` | A question, then the connection is lost before an answer, and in the middle of a sentence | 3 times |
| `told` | The same, with the next session told what was said | 3 times |
| `quota` | Six questions, of more than twice the tokens of a minute | Once |
| `hour` | Silence until Google closes the session, then a question | Once |

- **The folder:** `clips/`, `logs/` with a file for each conversation, `key.txt`, `report.md`, and `live-test.txt`, which marks it as this tool's. The key is read as the agent reads its own, from its file, and is in no log.
- **An answer counts** only for the recordings and the engine's settings that it was asked with: after a change of either, the same command asks it again.
- **The report** says what the logs show, and where they do not show the thing itself, that it was not seen. It has a section for each question of [ADR-0033](../../docs/decisions/0033-the-cloud-s-own-engine-over-gemini-live.md), of [ADR-0034](../../docs/decisions/0034-metering-and-the-daily-budget.md) and of [ADR-0017](../../docs/decisions/0017-voice-models.md), decision 9, for a decision to cite.
- **What it does not show:** the robot's own microphone, its echo and its network, which only the robot can; and the noise of a room between two clips, which is pure silence here.
