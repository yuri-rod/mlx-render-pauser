# MLX RenderPauser

Pause a local GPU render mid-step, resume it later, and run the rest of your shot queue from a browser or your phone.

Built for long Apple Silicon MLX video jobs (20+ minutes per shot), where cancelling a render means losing all the work done so far. RenderPauser wraps the queue script you already have. Your pipeline keeps its own checks, file naming and GPU guards. RenderPauser adds the controls those scripts don't have.

The screenshots use the [demo manifest](examples/demo/manifest.json) and simulated job data.

| Desktop | Phone |
| --- | --- |
| <img src="docs/screenshots/desktop.png" alt="Desktop view: progress bar, controls, running job, queued shots and shot list" width="560"> | <img src="docs/screenshots/mobile.png" alt="Phone view: sticky controls and collapsed sections" width="240"> |

## Why

Video models on MLX hold 20 to 40 GB of unified memory and run for a long time. When you need the machine back for a call, a quick test or another app, your options are usually to let the render finish or kill it and start that shot over. RenderPauser freezes the render process tree in place. The step currently running resumes exactly where it stopped, and the rest of the queue continues after it.

## Features

- **Pause now / Resume.** Freezes the whole render process tree with job-control signals and continues it later from the same point. Wrappers that manage their own children (a GPU lock launcher, for example) receive `SIGTSTP` so they can suspend their workers cleanly.
- **Stop after this shot.** Lets the current shot finish, then stops the queue.
- **Stop now.** Wakes paused processes, asks wrappers to exit first so they can release locks, then terminates whatever is left.
- **Restart safely.** Finished shots are skipped. A shot that was interrupted or failed is checked before it reruns: an incomplete native video (wrong frame count or failed decode) is renamed to `*.interrupted-<time>`, never deleted.
- **Progress and ETA.** Parses step lines such as `step 4/6: 183.2s` from the log and shows a progress bar, average step time and ETA.
- **Jobs report.** Latest results (exit code, duration, output, resolution, decode check), the running job and the queue in order. The same report is available in the terminal with `--print`.
- **Survives controller restarts.** Renders run in their own session. Restart the controller and it reattaches to the running shot, then continues the queue.
- **Phone access.** `--lan` serves the page on your local network behind a per-install token.
- **Small footprint.** One Python file using only the standard library, plus one HTML page. No build step and no extra packages.

## Requirements

- macOS (Apple Silicon recommended) or Linux
- Python 3.10+
- A queue command that renders **one shot per call**, for example `run_queue.sh --only <shot>`
- A JSON manifest listing your shots
- Optional: `ffmpeg` and `ffprobe` on `PATH`, for the partial-render check on restart

RenderPauser does not render anything itself and has no MLX dependency. It works with any long-running command, MLX or not.

## Quick start (demo)

The demo uses a fake renderer, so you can try every button without a GPU:

```bash
git clone https://github.com/yuri-rod/mlx-render-pauser.git
cd mlx-render-pauser/examples/demo
python3 ../../renderpauser.py --open
```

Select shots, press **Start / Restart**, then try **Pause now**, **Resume** and **Stop now**. Print the jobs report from another terminal:

```bash
python3 ../../renderpauser.py --print
```

## Using it with your pipeline

1. Copy `config.example.json` to `config.json`, somewhere next to your project.
2. Set `queue_command` to the command that renders one shot. Use `{shot}`, `{out_dir}` and any of your setting names as placeholders.
3. Point `manifest` at your shot list and `out_dir` at the output folder.
4. Describe your output file names in `outputs`, so finished shots are recognised and skipped.
5. Run it:

```bash
python3 /path/to/renderpauser.py --config /path/to/config.json --open
```

The full option list is in [docs/CONFIG.md](docs/CONFIG.md).

### Manifest format

```json
{
  "shots": [
    {"shot": "shot-01-wide", "frames": 120, "beat": "A"},
    {"shot": "shot-02-closeup", "frames": 120, "speaker": "ANA", "line": "We start at dawn."}
  ]
}
```

Only `shot` is required. `frames` enables the frame-count check on restart. `beat`, `speaker` and `line` are shown in the shot list.

## Command line

```text
python3 renderpauser.py [--config config.json] [--port 8765] [--lan] [--open] [--print]
```

| Flag | Effect |
| --- | --- |
| `--config` | Config file (default `./config.json`). Relative paths inside it resolve from the config's folder. |
| `--port` | HTTP port (default `8765`). |
| `--lan` | Also listen on the local network and print a phone link with an access token. |
| `--open` | Open the page in your default browser. |
| `--print` | Print latest, running and queued jobs, then exit. Works while the controller is offline too. |

## How pause works

Pause sends `SIGSTOP` to every process in the render's tree. Processes that match `suspend_wrappers` get `SIGTSTP` instead, so a launcher can stop its own worker group and then itself. Resume sends `SIGCONT` to the tree, children first.

Things to know:

- **Memory stays allocated.** A paused MLX process keeps its unified memory and any lock it holds until you resume or stop it. Pause gives you CPU and GPU time back, not RAM.
- **GPU work already submitted finishes first.** The process freezes between Metal command buffers. In testing, a 6-step MiniMax H3 Flex render (768p, MLX) was paused for 13 seconds during step 1. That step took 199 s, against 166 to 181 s for the other five. The render completed all six steps, and the 2560x1440 upscaled output decoded cleanly and passed QC.
- **Wall-clock deadlines keep counting.** If your launcher enforces a timeout, time spent paused counts toward it.
- **Long pauses are your call.** Any network connection the job holds (for example to a model server) may time out while paused. Local MLX CLI renders were the tested case.

## Phone access and security

By default the server listens on `127.0.0.1` only. With `--lan` it also listens on your network and prints a link like:

```
Phone (same network): http://192.168.1.20:8765/?t=<token>
```

Opening that link once sets an `HttpOnly`, `SameSite=Strict` cookie for 30 days. Requests from other machines without the token get `403`. Requests from the machine itself need no token. Every action requires a JSON `POST` whose `Origin` matches the host. The token is stored in `<state_dir>/.token` with mode `600`; delete the file to rotate it.

There is no TLS. Use `--lan` on networks you trust. For remote access, put it behind a VPN such as Tailscale rather than exposing the port to the internet.

## Files it writes

All of these go in `state_dir` (default: the config's folder):

| File | Purpose |
| --- | --- |
| `state.json` | Queue state, per-shot status, history and events |
| `logs/<time>-<shot>.log` | Full stdout and stderr of each shot |
| `.token` | Phone access token |
| `.controller.lock` | Prevents two controllers from driving the same queue |

## Tests

Run `python3 -m unittest discover -s tests` from the repository root. The tests use a temporary loopback HTTP server and a mock controller. Queue requests accept JSON objects up to 1 MiB. Send shot names as a list of strings and `settings.dry_run` as a boolean.

## Limitations

- One queue per controller, and one shot rendering at a time.
- Progress parsing depends on your renderer printing step lines. Adjust `progress.step_regex` to match its output.
- The partial-render check needs `ffmpeg` and `ffprobe`. Without them, an interrupted native file is always moved aside and re-rendered.
- Windows is not supported (no `SIGSTOP`).

## License

[MIT](LICENSE)
