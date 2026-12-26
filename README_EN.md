# Personal AI Video Production Console

[简体中文](README.md)

A local short-form video workbench for developing a topic, writing a script, building audio, rendering a vertical video, and packaging the final delivery. The Apple HIG-inspired interface follows the system light or dark appearance and supports a manual toggle.

## Quick start

```sh
./start.sh
```

Open <http://127.0.0.1:8899>. The console requires Python 3.9+ and no pip packages. Install FFmpeg for audio processing and Node.js 22+, Chrome or Chromium, and CJK fonts for rendering. macOS uses `say` for scratch narration, and Linux supports eSpeak NG. You can also upload narration.

The console includes eight native 1080 × 1920 Canvas skins in `skins/library/`: Retro Papercut, Surreal Collage, Sketch Notebook, Dark Tech, 3D Cartoon, Flat Flowchart, Retro Newspaper, and Neon Cyberpunk.

Use Preferences to configure a MiniMax key and voice ID, an OpenAI-compatible endpoint, a local music library, or a Jianying draft folder. Codex CLI is optional. Use the [Chinese guide](README.md#docker) for Docker setup. Local settings and projects live in `data/` and `projects/`.

[MIT license](LICENSE).
