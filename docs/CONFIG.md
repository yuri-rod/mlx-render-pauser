# Configuration reference

RenderPauser reads one JSON file (`--config`, default `./config.json`). Relative paths in it resolve from the config file's folder, and the queue command runs from that folder too.

A complete example lives in [`config.example.json`](../config.example.json). A minimal working one is in [`examples/demo/config.json`](../examples/demo/config.json).

## Keys

| Key | Required | Description |
| --- | --- | --- |
| `queue_command` | yes | Argument list run once per shot. Placeholders: `{shot}`, `{out_dir}`, `{manifest}`, plus every key in `settings`. |
| `manifest` | yes | JSON file with your shot list. |
| `out_dir` | yes | Folder where your pipeline writes outputs. Used for done detection and the jobs report. |
| `shots_key` | no | Key holding the shot array in the manifest. Default `shots`. |
| `allowed_job_kinds` | no | Only admit manifest entries whose `kind` matches this list, for example `["render"]`. Filters shots, pending jobs and recent results, including after restart. The shared manifest and history remain intact. Omit to allow all kinds. |
| `allow_dry_run` | no | Default `true`. Set `false` for a production render queue to hide dry-run controls and results and reject dry-run requests. |
| `dry_run_args` | no | Arguments appended when the dry-run checkbox is ticked. Default `["--dry-run"]`. |
| `state_dir` | no | Where state, logs, token and lock live. Default: the config's folder. |
| `settings` | no | Dropdowns shown on the page. Each entry is `{"choices": [...], "default": "..."}`. Values are passed into `queue_command` and `outputs`. |
| `outputs` | no | Glob patterns, relative to `out_dir`, for the files your pipeline writes. Placeholders as in `queue_command`. Recognised names: `native`, `final`, `qc`. |
| `done_output` | no | Which `outputs` entry marks a shot as finished, for example `"qc"`. Without it, nothing counts as done and every Start re-runs every selected shot. |
| `done_output_by` | no | Overrides `done_output` for specific setting values, for example `{"stage": {"render": "native"}}`. |
| `suspend_wrappers` | no | Substrings that identify wrapper processes, such as a GPU-lock launcher, that handle `SIGTSTP` and suspend their own children. They get `SIGTSTP` on pause instead of `SIGSTOP`. |
| `reattach_match` | no | Substrings that identify your render process when the controller restarts. Default: the first two words of `queue_command`. |
| `progress.step_regex` | no | Regex with three groups (current step, total steps, seconds for that step). Default `^\s*step (\d+)/(\d+): ([\d.]+)s`. |
| `progress.stage_regex` | no | Regex with one group naming the current stage. Default `^== (\w+) ==`. |

## Output kinds

| Kind | Used for |
| --- | --- |
| `native` | The raw render. On restart after an interruption, it is checked against the manifest's `frames` and with a full decode, then moved aside if incomplete. |
| `final` | The finished deliverable, such as an upscaled file. If it exists without a matching `qc` file after an interruption, it is moved aside. |
| `qc` | A JSON QC record. If it contains `output`, `decode_ok`, `output_probe` (ffprobe JSON) or `admission.peak_gib`, the jobs report shows those values. |

## Example: one-shot-per-call MLX pipeline

```json
{
  "queue_command": ["/bin/bash", "/path/to/run_queue.sh", "--tier", "{tier}", "--only", "{shot}", "--out", "{out_dir}"],
  "manifest": "/path/to/takes/manifest.json",
  "out_dir": "/path/to/output",
  "settings": {"tier": {"choices": ["480p", "768p"], "default": "768p"}},
  "outputs": {
    "native": "{shot}-{tier}.mp4",
    "qc": "{shot}-{tier}-final.qc.json"
  },
  "done_output": "qc",
  "suspend_wrappers": ["gpu-run"]
}
```

## Requirements for the queue command

- It renders exactly the shot named in its arguments, then exits.
- Exit code `0` means success. Any other code marks the shot failed, and the queue moves on.
- It should skip work it has already done. RenderPauser relies on this when a shot is retried.
- It prints progress to stdout or stderr if you want the progress bar.
