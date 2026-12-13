# UDC — Bobi.Studio format converter

*[Version française](README.md)*

Up, down and cross converter: adapts a video input to the chosen output format.
Submodule of [bobi.studio](https://github.com/bob-integration/bobistudio), mounted at `plugins/udc/`.

## What it does

- **Resolution**: any, bilinear or nearest.
- **Frame rate**: 25, 50 and exact fractional rates (23.976, 29.97, 59.94), by repeating or
  dropping frames.
- **Chroma**: 4:2:0, 4:2:2, 4:4:4.
- **Scan**: progressive and interlaced, on input and output. Two fields are never resized as
  one full frame.
- **Deinterlacing**, your choice: bob (default, no latency), weave, or motion-adaptive bwdif
  (C kernel, one field of latency).
- **Genlock**: output locked to the PTP grid, or free-running.

The output format can be changed live. Colour space conversion is not done here.

## Cabling

On the Cables page, two incompatible formats bring up a proposal: insert a UDC, reuse one, or
cable anyway.

## Slice mode

At the same frame rate and in progressive, the output is published band by band, with no added
frame of latency. Global setting: Settings → MXL.

## Control

Format, deinterlacing and genlock are driven by macros (`param_tree`). `GET /state` returns the
effective configuration; `:8080` publishes the frame rate and counters.

## License

GNU GPL v3 or later — see `LICENSE`.
