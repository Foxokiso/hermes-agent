---
title: "Comfyui Colab Drive — Run ComfyUI jobs on a Colab GPU through Google Drive"
sidebar_label: "Comfyui Colab Drive"
description: "Run ComfyUI jobs on a Colab GPU through Google Drive"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Comfyui Colab Drive

Run ComfyUI jobs on a Colab GPU through Google Drive.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/creative/comfyui-colab-drive` |
| Path | `optional-skills/creative/comfyui-colab-drive` |
| Version | `0.1.0` |
| Author | ['Foxokiso', 'Hermes Agent'] |
| License | MIT |
| Platforms | macos, linux, windows |
| Tags | `comfyui`, `colab`, `google-drive`, `image-generation`, `gpu`, `stable-diffusion` |
| Related skills | [`comfyui`](../../optional/creative/creative-comfyui.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# ComfyUI Colab Drive Skill

Runs ComfyUI API-format workflows on a Colab A100 without a public tunnel: Hermes uploads the job
to Google Drive, the notebook from `Foxokiso/hermes-comfy-colab-gateway` runs it, and Hermes waits
for the images and downloads them. It does not start the GPU (a person opens the Colab tab once per
session) and only returns image outputs. For a local or Comfy Cloud server, use `comfyui` instead.

## When to Use

- The user wants an image from their Colab ComfyUI ("render this on the A100", "run it on Colab").
- The user hands over an API-format workflow JSON and wants it run remotely.
- A ComfyUI job is needed but no local GPU or reachable ComfyUI server exists.

## Prerequisites

- The Colab notebook is open with an A100 and **all cells run**, including the last (watch) cell:
  `https://colab.research.google.com/github/Foxokiso/hermes-comfy-colab-gateway/blob/main/COMFYUI_GAY621_A100.ipynb`
- A Drive OAuth token file (`client_id`, `client_secret`, `refresh_token`) for the **same Google
  account** the Colab tab mounts. Path comes from `comfyui_colab_drive.token_file`.
- `My Drive/AI-jobs/` and `My Drive/AI-outputs/` exist (the notebook's Drive cell creates them).
- The workflow is ComfyUI **API format** (every node has `class_type`), not the editor format.

## How to Run

All commands go through `terminal`, print one JSON object, and use the skill-relative script
`scripts/colab_drive.py`. Pass `--token` with the configured token path before the subcommand.

```bash
python scripts/colab_drive.py --token ~/.google_drive_token.json status
python scripts/colab_drive.py --token ~/.google_drive_token.json run job_api.json --set 6.text="a red fox in snow" --set 3.seed=random --out ~/Pictures/comfyui-colab
```

## Quick Reference

| Command | What it does |
|---|---|
| `status` | Drive account, pending jobs, Colab worker heartbeat (`alive` / `stale` / `unknown`) |
| `submit WF [--set N.IN=V ...] [--prefix P]` | Upload `WF` as `AI-jobs/<job>.json`; prints the job name |
| `wait JOB [--out DIR] [--timeout S]` | Poll until the job is in `_done/` or `_failed/`; download images |
| `run WF ...` | `submit` then `wait` |

`--set NODE.INPUT=VALUE` edits a node input before upload. VALUE is parsed as JSON when it can be
(`3.steps=30`, `3.cfg=6.5`), else kept as text. `random` gives a new seed. Exit codes: 0 ok,
1 usage/auth, 2 failed on Colab, 3 timed out.

## Procedure

1. Run `status`. If `worker` is not `alive`, give the user the Colab URL from the output and ask
   them to connect the A100 and run all cells. Do not submit until it is alive, or tell the user the
   job will sit in the queue.
2. Get the workflow. Use the user's file, or adapt one from the `comfyui` skill's `workflows/`
   (the Colab checkpoint name must match what the notebook installed). Read it with `read_file` to
   find the node ids for the positive prompt (`CLIPTextEncode.text`), seed (`KSampler.seed`) and
   size (`EmptyLatentImage.width/height`).
3. Run `run` with `--set` overrides and `--out` set to `comfyui_colab_drive.output_dir`. Use a
   `--timeout` of 900 or more for the first job of a session (model load) or large batches.
4. On exit 0, show the user the `saved` paths (`vision_analyze` can check the image if asked).
5. On exit 2, report the failure and ask the user for the notebook cell output; usual causes are a
   missing model file, a custom node not installed on Colab, or a bad input name.
6. On exit 3, run `status`. A `stale` worker means the Colab runtime stopped; the job stays in
   `AI-jobs/` and runs when the user restarts the notebook, after which `wait JOB` picks it up.

## Pitfalls

- **Wrong Google account.** Colab writes to whichever account is signed into that tab. If
  `drive_account` in `status` differs from the Colab account, jobs are never seen.
- **Drive sync lag.** The Colab Drive mount can take up to a minute to see a new upload. Waits under
  two minutes are normal, not a failure.
- **Editor-format JSON** is rejected locally. Ask for Workflow -> Export (API) from ComfyUI.
- **Links are not editable with `--set`.** An input whose value is `["4", 0]` comes from another
  node; set the source node instead.
- **Only images come back.** Video, audio and 3D nodes finish but are not copied to `AI-outputs/`.
- **Free Colab disconnects** idle runtimes; the heartbeat goes `stale` within about two minutes.

## Verification

- `status` returns `ok: true`, the expected `drive_account`, and `worker: alive`.
- `run` on a small SDXL graph returns `state: done` with at least one `saved` file that opens.
- Tests: `scripts/run_tests.sh tests/skills/test_comfyui_colab_drive_skill.py -q`.
