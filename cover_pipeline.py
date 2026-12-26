"""Generate self-contained Canvas cover stages and render them with the studio's still exporter."""

import base64
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import struct
import tempfile

from visual_pipeline import RENDERERS, run_renderer


SANS = '"PingFang SC", "Microsoft YaHei", sans-serif'
SERIF = '"Songti SC", "Noto Serif CJK SC", SimSun, serif'
HAND = '"Kaiti SC", KaiTi, "PingFang SC", sans-serif'


@dataclass(frozen=True)
class Skin:
    texture: str
    ground: str
    panel: str
    ink: str
    accent: str
    detail: str
    font: str


# Swatches come from the corresponding portrait master, including its light/dark ground.
SKINS = {
    "胡泊电影科普": Skin("cinemaAmber", "#0a0a0c", "#171411", "#f4f5f3", "#d6a165", "#9e5f34", SERIF),
    "复古剪纸": Skin("cutPaper", "#e8e0d0", "#f4ecdb", "#132d4a", "#d41928", "#ef7200", SERIF),
    "超现实拼贴": Skin("collage", "#e9e5d9", "#f6f3ea", "#0b1615", "#f75e18", "#43a9ad", SERIF),
    "手绘笔记": Skin("notebook", "#f6f6ef", "#fcfcf8", "#15192d", "#f8711c", "#98999a", HAND),
    "黑底科技": Skin("circuit", "#05070b", "#1a1713", "#f1efe4", "#e5cf95", "#746f61", SANS),
    "立体卡通": Skin("clay", "#2f2e2f", "#262527", "#f3f4f8", "#569bd0", "#6fd47a", SANS),
    "扁平流程图": Skin("flow", "#fcf9ec", "#fffdf6", "#1a1410", "#fbbf2f", "#2373ce", SANS),
    "复古报刊": Skin("newsprint", "#fdfdfb", "#fdfdfb", "#1a1a1a", "#bb3633", "#1d3d8a", SERIF),
    "霓虹赛博": Skin("neon", "#05030f", "#120a2e", "#f2f8ff", "#ff3fa4", "#27e1ff", SANS),
}

IP_ASSETS_DIR = Path(__file__).resolve().parent / "skins" / "ip_assets"

COVER_LAYOUTS = {
    "ip_buddy": {"name": "IP 双搭档（小D+本人动漫）", "description": "本人小动漫与红围巾小D同框出镜，专属频道标识封面"},
    "impact_poster": {"name": "大字报冲击", "description": "居中巨幅标题与反色强调条"},
    "editorial_card": {"name": "杂志封面", "description": "刊头、期号与中央金句卡片"},
    "minimal_apple": {"name": "极简留白", "description": "左对齐标题、光晕与几何细线"},
}


def list_cover_layouts():
    """Return JSON-ready layout metadata in display order."""
    return [dict(id=key, **value) for key, value in COVER_LAYOUTS.items()]


_STAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>竖屏封面</title>
<style>*{margin:0;padding:0}html,body{width:1080px;height:1920px;overflow:hidden;position:relative}canvas{display:block}</style>
</head><body><canvas id="stage" width="1080" height="1920"></canvas>
<script>
(() => {
'use strict';
const {title, subtitle, badge, layout, skin:s, ipAssets} = __COVER_DATA__;
const g = document.getElementById('stage').getContext('2d');
const W = 1080, H = 1920;
const rect = (x,y,w,h,color) => { g.fillStyle = color; g.fillRect(x,y,w,h); };
function path(points, color, width = 0) {
  g.beginPath();
  g.moveTo(...points[0]);
  for (const point of points.slice(1)) g.lineTo(...point);
  if (width) { g.strokeStyle = color; g.lineWidth = width; g.stroke(); }
  else { g.closePath(); g.fillStyle = color; g.fill(); }
}
function disc(x,y,r,color) {
  g.beginPath(); g.arc(x,y,r,0,2*Math.PI); g.fillStyle = color; g.fill();
}
function halo(x,y,r,color,alpha='ff') {
  const field = g.createRadialGradient(x,y,0,x,y,r);
  field.addColorStop(0,color+alpha); field.addColorStop(1,color+'00');
  rect(x-r,y-r,2*r,2*r,field);
}
// Each material has a distinct print, surface or lighting treatment. The strong
// shapes live outside the copy area, leaving the typography readable at phone size.
const surfaces = {
  cinemaAmber() {
    halo(540, 1520, 620, s.accent, '38');
    halo(540, 760, 520, s.detail, '24');
    rect(120, 210, 840, 1, s.accent + '55');
    rect(120, 1690, 840, 1, s.accent + '44');
    for (let i = 0; i < 2600; i++) {
      const x = (i * 419) % W, y = (i * i * 19 + i * 83) % H;
      rect(x, y, 2, 2, '#ffffff0d');
    }
  },
  cutPaper() {
    for (let i=0; i<4000; i++) {
      const x = (i*397)%W, y = (i*i*23+i*71)%H;
      rect(x,y,3+i%7,2,s.ink+'13');
    }
    path([[0,1480],[135,1541],[284,1575],[453,1660],[560,1680],[970,1920],[0,1920]],s.ink);
    path([[0,1610],[134,1650],[298,1706],[340,1704],[670,1850],[825,1920],[0,1920]],s.accent);
    path([[832,0],[1080,0],[1080,187],[975,122]],s.detail);
  },
  collage() {
    disc(870,1630,218,s.accent);
    path([[0,1670],[505,1538],[490,1580],[534,1587],[474,1632],[516,1650],[0,1860]],s.detail);
    for (let i=0; i<23; i++) {
      const t=i/22, span=135*Math.sin(Math.PI*t);
      rect(820-span,1475+i*11,2*span+1,4,s.ink);
    }
    path([[745,210],[801,136],[860,212],[807,192]],s.detail);
  },
  notebook() {
    for (let y=82;y<H;y+=62) rect(0,y,W,1,s.detail+'55');
    rect(54,0,2,H,s.accent+'80');
    for (let y=126; y<H; y+=192) disc(26,y,9,s.detail+'77');
    path([[178,1665],[395,1642],[374,1676],[589,1645],[551,1686],[867,1636]],s.accent,18);
    path([[214,1697],[387,1679],[366,1708],[660,1668]],s.ink,3);
  },
  circuit() {
    halo(800,1550,510,s.accent,'4a');
    for (let i=0;i<7;i++) {
      const y=1550+i*37;
      path([[0,y],[210,y],[286,y+76],[678,y+76],[750,y+4],[1030,y+4]],s.detail,2);
      disc(1030,y+4,4,s.accent);
    }
  },
  clay() {
    function bead(x,y,r,color) {
      disc(x+12,y+20,r,s.panel);
      const light=g.createRadialGradient(x-r*.35,y-r*.4,2,x,y,r);
      light.addColorStop(0,s.ink); light.addColorStop(.38,color); light.addColorStop(1,s.panel);
      disc(x,y,r,light);
    }
    for(let y=0;y<H;y+=110) rect(0,y,W,52,s.panel+'48');
    bead(769,1660,196,s.accent); bead(455,1756,94,s.detail); bead(982,228,56,s.detail);
  },
  flow() {
    for (let x=20;x<W;x+=54) for(let y=16;y<H;y+=54) rect(x,y,3,3,s.ink+'19');
    path([[182,1650],[459,1650],[459,1750],[854,1750]],s.ink,5);
    disc(182,1650,52,s.accent);
    path([[459,1598],[511,1650],[459,1702],[407,1650]],s.detail);
    rect(815,1710,82,80,s.accent);
  },
  newsprint() {
    rect(90,1520,900,4,s.ink); rect(90,1531,900,1,s.ink);
    for(let col=0;col<3;col++) for(let row=0;row<21;row++)
      rect(90+col*308,1568+row*14,278-(row%7===6?69:0),3,s.detail+'70');
    for(let y=0;y<85;y+=9) for(let x=0;x<W;x+=9) disc(x+y%2*4,y,1.5,s.ink+'44');
  },
  neon() {
    for(let y=0;y<H;y+=13) rect(0,y,W,2,s.detail+'14');
    for(let i=-5;i<=5;i++) path([[540+i*30,1510],[540+i*220,H]],s.accent,3);
    for(const y of [1510,1530,1568,1630,1735,1900]) rect(0,y,W,3,s.detail);
    path([[805,240],[875,170],[1002,170]],s.accent,6);
  }
};

const segmenter = typeof Intl.Segmenter === 'function'
  ? new Intl.Segmenter('zh', {granularity:'grapheme'}) : null;
function glyphs(text) {
  return segmenter ? Array.from(segmenter.segment(text), part=>part.segment) : Array.from(text);
}
// Keep Latin words together where possible. Attach closing punctuation to the
// preceding unit and split an overlong individual word at grapheme boundaries.
function tokens(text) {
  const parts = text.match(/[A-Za-z0-9_]+|[^A-Za-z0-9_]+/gu) || [];
  const result=[];
  for (const part of parts) {
    for (const ch of (/^[A-Za-z0-9_]/.test(part) ? [part] : glyphs(part))) {
      if (result.length && /^[，。；：！？、）》」』,.!?%]/u.test(ch)) result[result.length-1]+=ch;
      else result.push(ch);
    }
  }
  return result;
}
function extent(text) {
  const m=g.measureText(text);
  const left=Math.max(0,m.actualBoundingBoxLeft || 0);
  const right=Math.max(m.width,m.actualBoundingBoxRight || 0);
  return {left,width:left+right};
}
function wrap(paragraph, width) {
  const lines=[];
  let line='';
  function append(unit) {
    if (line && extent(line+unit).width>width) { lines.push(line.trimEnd()); line=''; }
    if (line || unit.trim()) line+=unit;
  }
  for (const token of paragraph) {
    if (extent(token).width>width) glyphs(token).forEach(append);
    else append(token);
  }
  lines.push(line.trimEnd());
  return lines;
}
// Fit both dimensions, then even out the line lengths at the selected size.
function textBlock(text, x,y,w,h, maxSize, weight, align, invertLast=false) {
  if (!text) return;
  const paragraphs=text.split(/\r\n?|\n/).map(tokens);
  g.textAlign='left'; g.textBaseline='alphabetic'; g.direction='ltr';
  function at(size, width) {
    g.font=weight+' '+size+'px '+s.font;
    return paragraphs.flatMap(p=>wrap(p,width));
  }
  let lo=1, hi=maxSize, size=1;
  while(lo<=hi) {
    const mid=(lo+hi)>>1, lines=at(mid,w);
    if (lines.length*mid*1.26<=h && lines.every(line=>extent(line).width<=w)) {
      size=mid; lo=mid+1;
    } else hi=mid-1;
  }
  const full=at(size,w);
  let narrow=1, wide=w;
  while (wide-narrow>2) {
    const mid=(wide+narrow)>>1, lines=at(size,mid);
    if (lines.length<=full.length && lines.every(line=>extent(line).width<=mid)) wide=mid;
    else narrow=mid;
  }
  const lines=at(size,wide), leading=size*1.26;
  let center=y+(h-(lines.length-1)*leading)/2;
  for(const [i,line] of lines.entries()) {
    const e=extent(line), metrics=g.measureText(line);
    const left=align==='center' ? x+(w-e.width)/2 : x;
    const inverse=invertLast && i===lines.length-1;
    if(inverse) {
      rect(left-12,center-leading*.5,e.width+24,leading,s.ink);
      rect(left-12,center-leading*.5,6,leading,s.accent);
    }
    g.fillStyle=inverse ? s.ground : s.ink;
    const rise=metrics.actualBoundingBoxAscent ?? size*.8;
    const drop=metrics.actualBoundingBoxDescent ?? size*.2;
    g.fillText(line,left+e.left,center+(rise-drop)/2);
    center+=leading;
  }
}

function impactPoster() {
  rect(506,165,68,14,s.accent);
  textBlock(badge || '系列精选',120,209,840,95,46,700,'center');
  textBlock(title,160,430,760,733,184,900,'center',true);
  textBlock(subtitle,160,1255,760,216,55,600,'center');
}
function editorialCard() {
  textBlock(badge || '封面特刊',94,161,675,136,85,800,'left');
  textBlock('Nº 01',795,188,191,95,44,600,'center');
  rect(90,321,900,6,s.ink); rect(90,336,900,2,s.ink);
  rect(168,472,760,735,s.detail); rect(160,462,760,735,s.ink);
  rect(163,465,754,729,s.panel); rect(205,529,70,13,s.accent);
  textBlock(title,206,580,668,508,132,800,'left');
  rect(206,1134,668,2,s.ink);
  textBlock(subtitle,160,1240,760,219,47,500,'left');
}
function minimalApple() {
  g.save(); g.globalAlpha=.14; halo(832,586,295,s.accent); g.restore();
  g.beginPath(); g.arc(832,586,160,-2.64,-.1);
  g.strokeStyle=s.detail; g.lineWidth=2; g.stroke();
  disc(832+160*Math.cos(-.1),586+160*Math.sin(-.1),5,s.accent);
  textBlock(badge,160,165,760,82,32,600,'left');
  rect(160,686,55,6,s.accent);
  textBlock(title,160,741,760,445,136,700,'left');
  textBlock(subtitle,160,1240,760,208,45,400,'left');
}
let loadedIp = null;
function drawIpSprites(ownerImg, xiaodImg) {
  if (!ownerImg || !xiaodImg) return;
  const drawOne = (img, targetH, x, isRight) => {
    const nw = img.naturalWidth || img.width || 0;
    const nh = img.naturalHeight || img.height || 0;
    if (!nw || !nh) return;
    const w = targetH * (nw / nh);
    const drawX = isRight ? (W - x - w) : x;
    const drawY = H - (isRight ? 164 : 148) - targetH;
    g.save();
    g.shadowColor = 'rgba(0,0,0,0.34)';
    g.shadowBlur = 34;
    g.shadowOffsetX = 0;
    g.shadowOffsetY = 22;
    g.drawImage(img, drawX, drawY, w, targetH);
    g.restore();
  };
  drawOne(ownerImg, 690, 64, false);
  drawOne(xiaodImg, 560, 42, true);
}
function loadIpAssets() {
  if (loadedIp) return Promise.resolve(loadedIp);
  if (typeof Image === 'undefined' || !ipAssets || !ipAssets.owner || !ipAssets.xiaod) {
    return null;
  }
  const loadOne = src => new Promise(resolve => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => resolve(null);
    img.src = src;
  });
  return Promise.all([loadOne(ipAssets.owner), loadOne(ipAssets.xiaod)]).then(([ownerImg, xiaodImg]) => {
    loadedIp = { ownerImg, xiaodImg };
    return loadedIp;
  });
}
function ipBuddy() {
  g.save();
  halo(540, 1460, 560, s.accent, '2a');
  halo(295, 1735, 195, '#000000', '44');
  halo(775, 1725, 215, '#000000', '44');
  g.restore();
  rect(490, 138, 100, 10, s.accent);
  textBlock(badge || '小D × 深度科普', 120, 172, 840, 84, 42, 700, 'center');
  textBlock(title, 90, 295, 900, 500, 128, 900, 'center', true);
  textBlock(subtitle, 140, 845, 800, 150, 48, 600, 'center');
  if (loadedIp) {
    drawIpSprites(loadedIp.ownerImg, loadedIp.xiaodImg);
    return null;
  }
  const pending = loadIpAssets();
  if (pending) {
    return pending.then(pair => {
      if (pair) drawIpSprites(pair.ownerImg, pair.xiaodImg);
    });
  }
  return null;
}
const layouts={ip_buddy:ipBuddy,impact_poster:impactPoster,editorial_card:editorialCard,minimal_apple:minimalApple};
window.seek = function seek() {
  g.save();
  rect(0,0,W,H,s.ground);
  g.save();
  g.globalAlpha=layout==='minimal_apple' ? .18 : .92;
  surfaces[s.texture]();
  g.restore();
  const pending = layouts[layout]();
  g.restore();
  return pending;
};
const initialPending = window.seek(0);
if (initialPending && typeof initialPending.then === 'function') {
  window.ready = false;
  window.__READY__ = false;
  initialPending.then(() => { window.ready = true; window.__READY__ = true; });
} else {
  window.ready = true;
  window.__READY__ = true;
}
})();
</script></body></html>
"""


def build_cover_html(title, subtitle="", badge="", style="复古剪纸", layout="impact_poster",
                     output_html_path=None):
    """Return the standalone HTML; optionally write that same page to disk."""
    if not isinstance(title, str) or not title.strip():
        raise ValueError("封面标题不能为空。")
    if not isinstance(subtitle, str) or not isinstance(badge, str):
        raise TypeError("副标题和角标必须是文本。")
    if style not in SKINS or layout not in COVER_LAYOUTS:
        raise ValueError(f"未知封面画风或版式：{style} / {layout}")
    ip_assets = None
    if layout == "ip_buddy":
        owner_p = IP_ASSETS_DIR / "ip_owner.png"
        xiaod_p = IP_ASSETS_DIR / "ip_xiaod.png"
        if owner_p.is_file() and xiaod_p.is_file():
            ip_assets = {
                "owner": "data:image/png;base64," + base64.b64encode(owner_p.read_bytes()).decode("ascii"),
                "xiaod": "data:image/png;base64," + base64.b64encode(xiaod_p.read_bytes()).decode("ascii"),
            }
    data = dict(title=title.strip(), subtitle=subtitle.strip(), badge=badge.strip(),
                skin=asdict(SKINS[style]), layout=layout, ipAssets=ip_assets)
    # A literal '<' in JSON could close the HTML script element before JS parses it.
    html = _STAGE.replace("__COVER_DATA__", json.dumps(data).replace("<", r"\u003c"))
    if output_html_path is not None:
        target = Path(output_html_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html, encoding="utf-8")
    return html


@contextmanager
def _exclusive_cover(directory):
    # Lock the project cover directory itself; separate studio workers then share
    # one lock without creating a permanent lock file next to the deliverables.
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def render_cover_image(project_dir, title, subtitle="", badge="", style="复古剪纸",
                       layout="impact_poster", renderer=None):
    """Export PNG and return JSON-ready absolute paths and cover metadata.

    An injected renderer(argv, on_line) follows visual_pipeline.run_renderer.
    """
    html = build_cover_html(title, subtitle, badge, style, layout)
    directory = Path(project_dir).resolve() / "cover"
    if directory.is_symlink():
        raise ValueError("封面目录须位于项目内。")
    directory.mkdir(parents=True, exist_ok=True)
    stage = directory / "cover_stage.html"
    image = directory / "cover_9x16.png"
    with _exclusive_cover(directory), tempfile.TemporaryDirectory(dir=directory) as scratch:
        work = Path(scratch)
        draft = work / stage.name
        draft.write_text(html, encoding="utf-8")
        backup = work / "previous.html"
        if stage.exists():
            os.link(stage, backup)
        draft.replace(stage)
        try:
            (renderer or run_renderer)([
                "node", str(RENDERERS["9x16"]), str(stage), "--stills", "0",
                "--format", "png", "--prefix", "cover", "--outdir", str(work),
            ], lambda line: None)
            still = work / "cover_静帧_0.00s.png"
            if not still.is_file():
                raise RuntimeError("渲染器没有输出 0 秒封面静帧。")
            with still.open("rb") as stream:
                header = stream.read(24)
            if header != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", 1080, 1920):
                raise RuntimeError("渲染器输出的封面不是 1080×1920 PNG。")
            still.replace(image)
        except BaseException:
            if backup.exists():
                backup.replace(stage)
            else:
                stage.unlink(missing_ok=True)
            raise
    return {"image_path": str(image), "html_path": str(stage), "width": 1080, "height": 1920,
            "format": "png", "style": style, "layout": layout, "title": title.strip(),
            "subtitle": subtitle.strip(), "badge": badge.strip()}
