"""Render the studio's generated Canvas stage offscreen with macOS WebKit."""

import binascii
from pathlib import Path
import struct
import subprocess
import zlib


# The in-process WebView can draw with system fonts even when no window server
# or WebKit helper process is available. Read pixels directly because WebKit's
# PNG encoder can return an empty data URL in that environment.
_READ_PIXELS = r"""
ObjC.import("Cocoa");
ObjC.import("WebKit");

function run(args) {
    const view = $.WebView.alloc.initWithFrameFrameNameGroupName(
        $.NSMakeRect(0, 0, 1080, 1920), "stage", "stage");
    const html = $.NSString.stringWithContentsOfFileEncodingError(
        args[0], $.NSUTF8StringEncoding, null);
    view.mainFrame.loadHTMLStringBaseURL(html, $.NSURL.URLWithString("about:blank"));

    const evaluate = script => ObjC.unwrap(view.stringByEvaluatingJavaScriptFromString(script));
    const deadline = Date.now() + 15000;
    while (evaluate("String(window.__READY__)") !== "true") {
        if (Date.now() >= deadline) throw new Error("画布加载超时");
        $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(.02));
    }
    // Transfer strips to keep bridge strings small and avoid a second full bitmap.
    const stdout = $.NSFileHandle.fileHandleWithStandardOutput;
    const width = Number(evaluate("document.getElementById('stage').width"));
    const height = Number(evaluate("document.getElementById('stage').height"));
    if (width !== 1080 || ![1440, 1920].includes(height)) throw new Error("画布尺寸无效");
    stdout.writeData($(width + " " + height + "\n").dataUsingEncoding($.NSUTF8StringEncoding));
    for (let y = 0; y < height; y += 32) {
        const rows = Math.min(32, height - y);
        const encoded = evaluate(`(() => {
            const ctx = document.getElementById("stage").getContext("2d");
            const pixels = ctx.getImageData(0, ${y}, ${width}, ${rows}).data;
            let binary = "";
            for (let i = 0; i < pixels.length; i += 8192) {
                binary += String.fromCharCode(...pixels.subarray(i, i + 8192));
            }
            return btoa(binary);
        })()`);
        const bytes = $.NSData.alloc.initWithBase64EncodedStringOptions(encoded, 0);
        stdout.writeData(bytes);
    }
}
"""


def _chunk(tag, data):
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", binascii.crc32(tag + data)))


def render_still(command, on_line):
    """Export cover or carousel Canvas pixels using the shared still-renderer contract."""
    stage = Path(command[2])
    directory = Path(command[command.index("--outdir") + 1])
    prefix = command[command.index("--prefix") + 1]
    image = directory / (prefix + "_静帧_0.00s.png")
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-", str(stage)],
            input=_READ_PIXELS.encode(), capture_output=True, timeout=30, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("系统 WebKit 未能导出图片，请在 macOS 上重试。") from exc

    dimensions, _, pixels = result.stdout.partition(b"\n")
    if dimensions not in (b"1080 1440", b"1080 1920"):
        raise RuntimeError("系统 WebKit 返回的画布尺寸无效。")
    width, height = map(int, dimensions.split())
    stride = width * 4
    if len(pixels) != stride * height:
        raise RuntimeError("系统 WebKit 返回的图片像素不完整。")
    rows = b"".join(b"\0" + pixels[i:i + stride] for i in range(0, len(pixels), stride))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header)
                      + _chunk(b"IDAT", zlib.compress(rows)) + _chunk(b"IEND", b""))
