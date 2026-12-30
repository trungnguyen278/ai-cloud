# Third-party notices

The repository is released under the [MIT License](LICENSE), and holds no file of another project. The cloud's image, which its [Dockerfile](Dockerfile) builds, holds the libraries that `uv.lock` names, each with its own licence in its `.dist-info` folder. One of them holds models, under a licence that is not an open one:

| Package | From | Licence |
|---|---|---|
| `livekit-local-inference` 0.3.2, with its models for a voice and for the end of a turn | [LiveKit](https://pypi.org/project/livekit-local-inference/), which LiveKit Agents requires, and imports as it starts | Apache License 2.0 for the code, and the LiveKit Model License Agreement for the models: "you may use these LiveKit models freely but can only use them together with the LiveKit Agents framework" (its `MODEL_LICENSE`, read 2026-12-30) |

The cloud runs none of those models ([ADR-0032](docs/decisions/0032-the-agent-process.md), decision 7).
