#!/usr/bin/env python3
"""Full-canvas genuine UI renderer. One camera transform for stills, GIF and video.

All motion is sampled in timeline time. Media is decoded before compositing, so
previewing/seeking cannot accidentally freeze a GIF or use the previous video frame.
No screen capture, generated pointer, side panel, title card or simulated input.
"""
import argparse
import bisect
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess

from PIL import Image, ImageDraw, ImageFont


def interface_mode(cfg):
    return cfg.get('render', {}).get('layout', 'interface') == 'interface'


def smooth(u):
    u = max(0., min(1., u))
    return u * u * u * (u * (u * 6 - 15) + 10)


def sample_camera(keys, t):
    if t <= keys[0]['time']:
        return keys[0]['center'] + [keys[0]['zoom']]
    for a, b in zip(keys, keys[1:]):
        if t <= b['time']:
            q = (t - a['time']) / (b['time'] - a['time'])
            if b.get('ease', 'smooth') != 'linear':
                q = smooth(q)
            left, right = a['center'] + [a['zoom']], b['center'] + [b['zoom']]
            return [x + (y - x) * q for x, y in zip(left, right)]
    return keys[-1]['center'] + [keys[-1]['zoom']]


def camera_transform(state, source, viewport):
    sw, sh = source
    width, height = viewport
    x, y, zoom = state
    scale = min(width / sw, height / sh) * zoom
    vw, vh = width / scale, height / scale
    cx = sw / 2 if vw >= sw else max(vw / 2, min(sw - vw / 2, x * sw))
    cy = sh / 2 if vh >= sh else max(vh / 2, min(sh - vh / 2, y * sh))
    # Inverse map: original pixels -> output in exactly one resampling operation.
    return (1 / scale, 0, cx - vw / 2, 0, 1 / scale, cy - vh / 2)


def inside(root, value):
    root = Path(root).resolve()
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError('Media must be inside the project: ' + str(value))
    return path


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def decode_media(root, media, duration, fps):
    root = Path(root).resolve()
    src = inside(root, media['file'])
    if not src.is_file():
        raise ValueError('Missing media: ' + str(src))
    dynamic = src.suffix.lower() in ('.gif', '.mp4', '.mov', '.webm', '.mkv')
    if not dynamic:
        with Image.open(src) as im:
            if getattr(im, 'is_animated', False):
                raise ValueError('Animated format not supported; convert to GIF/MP4 first')
            return {'frames': [str(src.relative_to(root))], 'size': list(im.size),
                    'dynamic': False, 'source_sha256': file_hash(src)}
    if media.get('provenance') not in ('real-ui-steps', 'user-supplied', 'actual-result'):
        raise ValueError('GIF/video needs provenance: real-ui-steps, user-supplied or actual-result')
    rate, offset = float(media.get('rate', 1)), float(media.get('in', 0))
    ending = media.get('end', 'hold')
    if not (math.isfinite(rate) and .1 <= rate <= 8 and math.isfinite(offset) and offset >= 0):
        raise ValueError('Invalid media in/rate')
    if ending not in ('hold', 'loop', 'error'):
        raise ValueError('Invalid media end policy')
    identity = {'sha256': file_hash(src), 'rate': rate, 'in': offset,
                'duration': duration, 'fps': fps, 'end': ending, 'decoder_version': 2}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
    cache = root / '.cache' / 'interface-media' / key
    manifest = cache / 'decoded.json'
    if manifest.exists():
        saved = json.loads(manifest.read_text())
        if saved.get('identity') == identity and all((root / p).is_file() for p in saved['frames']):
            return saved
    cache.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() == '.gif':
        # GIF holds each image until its own next timestamp; trimming after a
        # sparse GIF decoder can otherwise discard a still-active final image.
        spans, ends, clock = [], [], 0.
        with Image.open(src) as gif:
            size = list(gif.size)
            for i in range(gif.n_frames):
                gif.seek(i)
                frame = gif.convert('RGB').copy()  # Pillow applies disposal/compositing.
                dt = max(.01, float(gif.info.get('duration', 100)) / 1000)
                path = cache / f'gif-{i:06d}.png'
                frame.save(path)
                spans.append(str(path.relative_to(root)))
                clock += dt
                ends.append(clock)
        if ending == 'error' and offset + duration * rate > clock + 1 / fps:
            raise ValueError('Media ended before this scene; choose hold/loop explicitly or shorten the scene')
        frames = []
        for i in range(math.ceil(duration * fps)):
            q = offset + i / fps * rate
            if ending == 'loop':
                q %= clock
            index = min(len(spans) - 1, bisect.bisect_right(ends, q + 1e-9))
            frames.append(spans[index])
        saved = {'identity': identity, 'frames': frames, 'size': size,
                 'dynamic': True, 'source_sha256': identity['sha256'],
                 'end': ending, 'source_duration': clock,
                 'rate_applied_during_decode': rate}
        manifest.write_text(json.dumps(saved, indent=2))
        return saved
    cmd = [shutil.which('ffmpeg') or 'ffmpeg', '-y', '-v', 'error']
    if ending == 'loop':
        cmd += ['-stream_loop', '-1']
    cmd += ['-i', str(src), '-an', '-vf',
            f'trim=start={offset}:duration={duration * rate},setpts=(PTS-STARTPTS)/{rate},fps={fps}',
            '-frames:v', str(math.ceil(duration * fps)), '-start_number', '0', str(cache / '%06d.png')]
    subprocess.run(cmd, check=True, capture_output=True)
    paths = sorted(cache.glob('[0-9]' * 6 + '.png'))
    if not paths:
        raise ValueError('Media range decoded no frames: ' + str(src))
    if ending == 'error' and len(paths) < math.ceil(duration * fps) - 1:
        raise ValueError('Media ended before this scene; choose hold/loop explicitly or shorten the scene')
    with Image.open(paths[0]) as im:
        size = list(im.size)
    saved = {'identity': identity, 'frames': [str(p.relative_to(root)) for p in paths],
             'size': size, 'dynamic': True, 'source_sha256': identity['sha256'],
             'end': ending, 'rate_applied_during_decode': rate}
    manifest.write_text(json.dumps(saved, indent=2))
    return saved


class InterfaceRenderer:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.cfg = json.loads((self.root / 'project.json').read_text())
        self.sop = json.loads((self.root / 'sop.json').read_text())
        canvas = self.sop['canvas']
        self.width, self.height = int(canvas['width']), int(canvas['height'])
        self.fps = int(canvas['fps'])
        render = self.cfg.get('render', {})
        if render.get('sidebar') is True:
            raise ValueError('interface layout has no sidebar; use legacy only when explicitly requested')
        self.band = int(render.get('caption_band', 112))
        if not 72 <= self.band <= self.height * .22:
            raise ValueError('caption_band must reserve 72px to 22% of the canvas')
        self.view_height = self.height - self.band
        self.background = render.get('background', '#fafafa')
        self.scenes, self.starts, cursor = [], [], 0.
        config_scenes = {s['id']: s for s in self.cfg['scenes']}
        previous = None
        for step in self.sop['steps']:
            duration = float(step['duration'])
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError('Invalid scene duration')
            self.starts.append(cursor)
            if step.get('kind') == 'cover':
                shot = next(s for s in self.sop['screenshots'] if s['id'] == step['screenshot'])
                scene = {'id': step['id'], 'start': cursor, 'duration': duration,
                         'cover': str(inside(self.root, shot['path']))}
            else:
                sc = config_scenes[step['id']]
                if sc.get('kind') == 'diagram' and not render.get('allow_diagrams', False):
                    raise ValueError('Interface tutorial body must show real UI; diagram scene: ' + sc['id'])
                media = sc.get('media') or sc.get('clip') or {'file': sc.get('shot')}
                if isinstance(media, str):
                    media = {'file': media}
                if not media.get('file'):
                    raise ValueError('Scene has no media/shot: ' + sc['id'])
                decoded = decode_media(self.root, media, duration, self.fps)
                camera = sc.get('camera', {})
                keys = camera.get('keyframes')
                if not keys:
                    if camera.get('static') or decoded['dynamic']:
                        keys = [{'time': 0, 'center': [.5, .5], 'zoom': 1}]
                    else:
                        raise ValueError('Still UI scene needs deliberate camera.keyframes or camera.static=true: ' + sc['id'])
                keys = json.loads(json.dumps(keys))
                if camera.get('inherit'):
                    if not camera.get('space') or not previous or previous.get('space') != camera.get('space') or previous['decoded']['size'] != decoded['size']:
                        raise ValueError('Camera inheritance needs the same explicit space and source dimensions')
                    last = previous['keys'][-1]
                    keys[0].update(center=last['center'][:], zoom=last['zoom'])
                self.validate_keys(keys, duration)
                if previous and previous.get('asset') == media['file'] and not camera.get('cut', False):
                    a, b = previous['keys'][-1], keys[0]
                    if a['center'] != b['center'] or a['zoom'] != b['zoom']:
                        raise ValueError('Same-source camera jumps; inherit it or explicitly set camera.cut=true')
                scene = {'id': step['id'], 'start': cursor, 'duration': duration,
                         'asset': media['file'], 'decoded': decoded, 'keys': keys,
                         'space': camera.get('space'), 'captions': step['captions'],
                         'annotations': sc.get('annotations', [])}
                previous = scene
            self.scenes.append(scene)
            cursor += duration
        self.duration = cursor
        self.frame_count = round(cursor * self.fps)
        if abs(self.frame_count / self.fps - cursor) > .001:
            raise ValueError('SOP duration must be aligned to the output frame rate')
        font = Path(__file__).resolve().parent.parent / 'assets/fonts/NotoSansSC-VF.ttf'
        self.font = ImageFont.truetype(str(font), int(render.get('caption_size', 44)))
        self.anno_font = ImageFont.truetype(str(font), 24)
        self.anno_font_sm = ImageFont.truetype(str(font), 20)
        for _f in (self.anno_font, self.anno_font_sm):
            try:
                _f.set_variation_by_name('Bold')
            except Exception:
                pass
        self.loaded = {}
        (self.root / 'qa').mkdir(exist_ok=True)
        (self.root / 'qa/interface-plan.json').write_text(json.dumps({
            'viewport': [self.width, self.view_height], 'caption_band': self.band,
            'frames': self.frame_count, 'scenes': self.scenes,
            'camera': 'single inverse affine mapping; quintic ease; no synthetic pointer',
        }, ensure_ascii=False, indent=2))

    @staticmethod
    def validate_keys(keys, duration):
        if not keys or keys[0].get('time') != 0:
            raise ValueError('Camera keyframes must start at time 0')
        last = -1
        for k in keys:
            vals = [k['time'], *k['center'], k['zoom']]
            if len(k['center']) != 2 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vals):
                raise ValueError('Camera values must be finite numbers')
            if not last < k['time'] <= duration + .000001 or not 1 <= k['zoom'] <= 5:
                raise ValueError('Invalid keyframe time/zoom')
            if not all(0 <= n <= 1 for n in k['center']):
                raise ValueError('Camera center is normalized to the original source')
            if k.get('ease', 'smooth') not in ('smooth', 'linear'):
                raise ValueError('Unknown easing')
            last = k['time']

    def load_image(self, path):
        if path not in self.loaded:
            if len(self.loaded) > 8:
                self.loaded.clear()
            self.loaded[path] = Image.open(path).convert('RGB')
        return self.loaded[path]

    def draw_caption(self, output, text):
        d = ImageDraw.Draw(output)
        d.rectangle((0, self.view_height, self.width, self.height), fill='#111315')
        if not text:
            return
        lines = ['']
        for c in text:
            if d.textlength(lines[-1] + c, font=self.font) > self.width - 128:
                lines.append('')
            lines[-1] += c
        if len(lines) > 2:
            raise ValueError('Caption exceeds two lines; align shorter speech clauses')
        line_height = self.font.size + 8
        top = self.view_height + (self.band - len(lines) * line_height) / 2
        for i, line in enumerate(lines):
            d.text((self.width / 2, top + i * line_height), line, font=self.font,
                   fill='white', anchor='mt')

    def draw_annotations(self, output, annotations, local):
        if not annotations:
            return
        overlay = Image.new('RGBA', output.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        W, H = self.width, self.view_height
        for a in annotations:
            s_t = float(a.get('start', 0.0))
            e_t = float(a.get('end', 999.0))
            if not (s_t <= local <= e_t):
                continue
            fade_in = min(1.0, max(0.0, (local - s_t) / 0.18))
            fade_out = min(1.0, max(0.0, (e_t - local) / 0.18))
            alpha = min(fade_in, fade_out)
            atype = a.get('type')
            if atype == 'shortcut_pill':
                keys = a.get('keys') or ([a['text']] if a.get('text') else [])
                label = str(a.get('label', ''))
                pos = a.get('pos', [0.50, 0.86])
                cx, cy = int(pos[0] * W), int(pos[1] * H)
                pad_x, gap, cap_pad = 18, 10, 12
                cap_widths = [int(d.textlength(str(k), font=self.anno_font)) + cap_pad * 2 for k in keys]
                plus_w = int(d.textlength('+', font=self.anno_font_sm)) + 8
                label_w = (int(d.textlength(label, font=self.anno_font_sm)) + 14) if label else 0
                total_w = pad_x * 2 + sum(cap_widths) + max(0, len(keys) - 1) * plus_w + label_w
                pill_h = 54
                x0, y0 = cx - total_w // 2, cy - pill_h // 2
                d.rounded_rectangle(
                    (x0, y0, x0 + total_w, y0 + pill_h),
                    radius=16,
                    fill=(17, 24, 20, int(224 * alpha)),
                    outline=(255, 255, 255, int(48 * alpha)),
                    width=2,
                )
                cur_x = x0 + pad_x
                for idx, (k, cw) in enumerate(zip(keys, cap_widths)):
                    d.rounded_rectangle(
                        (cur_x, y0 + 9, cur_x + cw, y0 + pill_h - 9),
                        radius=9,
                        fill=(45, 56, 50, int(245 * alpha)),
                        outline=(255, 255, 255, int(70 * alpha)),
                        width=1,
                    )
                    d.text((cur_x + cw / 2, y0 + pill_h / 2), str(k), font=self.anno_font,
                           fill=(244, 255, 249, int(255 * alpha)), anchor='mm')
                    cur_x += cw
                    if idx < len(keys) - 1:
                        d.text((cur_x + plus_w / 2, y0 + pill_h / 2), '+', font=self.anno_font_sm,
                               fill=(255, 255, 255, int(150 * alpha)), anchor='mm')
                        cur_x += plus_w
                if label:
                    d.text((cur_x + 10, y0 + pill_h / 2), label, font=self.anno_font_sm,
                           fill=(167, 243, 208, int(255 * alpha)), anchor='lm')
            elif atype == 'step_badge':
                text = str(a.get('text', ''))
                pos = a.get('pos', [0.04, 0.05])
                x0, y0 = int(pos[0] * W), int(pos[1] * H)
                tw = int(d.textlength(text, font=self.anno_font))
                pill_w, pill_h = tw + 56, 46
                d.rounded_rectangle(
                    (x0, y0, x0 + pill_w, y0 + pill_h),
                    radius=23,
                    fill=(17, 24, 20, int(224 * alpha)),
                    outline=(16, 185, 129, int(185 * alpha)),
                    width=2,
                )
                d.ellipse((x0 + 18, y0 + 17, x0 + 30, y0 + 29), fill=(16, 185, 129, int(255 * alpha)))
                d.text((x0 + 40, y0 + pill_h / 2), text, font=self.anno_font,
                       fill=(255, 255, 255, int(255 * alpha)), anchor='lm')
            elif atype == 'focus_callout' and isinstance(a.get('box'), list) and len(a['box']) == 4:
                bx, by, bw, bh = [float(v) for v in a['box']]
                x0, y0 = int(bx * W), int(by * H)
                x1, y1 = int((bx + bw) * W), int((by + bh) * H)
                rgb = (16, 185, 129)
                if str(a.get('color', '')).lower() in ('#c8102e', 'red', 'brand'):
                    rgb = (200, 16, 46)
                if a.get('spotlight', True):
                    dim = float(a.get('dim', 0.42))
                    spot = Image.new('RGBA', output.size, (0, 0, 0, 0))
                    sd = ImageDraw.Draw(spot)
                    sd.rectangle((0, 0, W, H), fill=(10, 14, 12, int(255 * dim * alpha)))
                    sd.rounded_rectangle((x0, y0, x1, y1), radius=14, fill=(0, 0, 0, 0))
                    overlay = Image.alpha_composite(spot, overlay)
                    d = ImageDraw.Draw(overlay)
                d.rounded_rectangle(
                    (x0, y0, x1, y1),
                    radius=14,
                    fill=(0, 0, 0, 0) if a.get('spotlight', True) else (*rgb, int(24 * alpha)),
                    outline=(*rgb, int(245 * alpha)),
                    width=4,
                )
                label = str(a.get('label', ''))
                if label:
                    tw = int(d.textlength(label, font=self.anno_font_sm))
                    lw, lh = tw + 26, 34
                    ly0 = max(8, y0 - lh - 8)
                    d.rounded_rectangle(
                        (x0, ly0, x0 + lw, ly0 + lh),
                        radius=17,
                        fill=(*rgb, int(240 * alpha)),
                    )
                    d.text((x0 + lw / 2, ly0 + lh / 2), label, font=self.anno_font_sm,
                           fill=(255, 255, 255, int(255 * alpha)), anchor='mm')
        composited = Image.alpha_composite(output.convert('RGBA'), overlay)
        output.paste(composited.convert('RGB'))

    def frame(self, t):
        idx = min(len(self.scenes) - 1, max(0, bisect.bisect_right(self.starts, t) - 1))
        scene = self.scenes[idx]
        local = max(0, min(t - scene['start'], scene['duration'] - 1 / self.fps))
        if scene.get('cover'):
            image = self.load_image(scene['cover'])
            if image.size != (self.width, self.height):
                raise ValueError('Opening cover must match the video canvas; keep portrait covers separate')
            return image.copy()
        decoded = scene['decoded']
        frame_index = min(len(decoded['frames']) - 1, int(math.floor(local * self.fps + 1e-7)))
        image = self.load_image(str(self.root / decoded['frames'][frame_index]))
        state = sample_camera(scene['keys'], local)
        transform = camera_transform(state, image.size, (self.width, self.view_height))
        viewport = image.transform((self.width, self.view_height), Image.Transform.AFFINE,
                                   transform, Image.Resampling.BICUBIC, fillcolor=self.background)
        result = Image.new('RGB', (self.width, self.height), '#111315')
        result.paste(viewport, (0, 0))
        self.draw_annotations(result, scene.get('annotations'), local)
        cue = next((c for c in scene['captions'] if c['start'] <= local < c['end']), None)
        self.draw_caption(result, cue['text'] if cue else '')
        return result

    def render_frames(self):
        out = self.root / 'frames'
        out.mkdir(exist_ok=True)
        for i in range(self.frame_count):
            self.frame(i / self.fps).save(out / f'{i:05d}.jpg', quality=95, subsampling=0)
            if i % 300 == 0:
                print(f'interface frame {i}/{self.frame_count}', flush=True)
        print(f'Full UI, bottom captions: {self.frame_count} frames', flush=True)


def write_preview_html(root):
    root = Path(root).resolve()
    sop = json.loads((root / 'sop.json').read_text())
    canvas = sop['canvas']; fps = int(canvas['fps'])
    total = round(sum(s['duration'] for s in sop['steps']) * fps)
    # Preview the actual rendered frames, including media decoding and captions.
    # No second camera implementation or wall-clock-driven animated GIF.
    html = '''<!doctype html><meta charset="utf-8"><title>工具界面教程预览</title>
<style>html,body{margin:0;background:#111;height:100%;overflow:hidden}img{width:100vw;height:100vh;object-fit:contain}</style>
<img id="frame" src="frames/00000.jpg"><script>
const FPS=__FPS__,COUNT=__COUNT__;window.READY=true;window.TOTAL=COUNT/FPS;
window.renderAt=t=>new Promise((resolve,reject)=>{const i=Math.min(COUNT-1,Math.max(0,Math.floor(t*FPS+1e-7)));const el=document.getElementById('frame');const url='frames/'+String(i).padStart(5,'0')+'.jpg';if(el.getAttribute('src')===url&&el.complete){resolve();return;}el.onload=()=>resolve();el.onerror=()=>reject(new Error('Render frames before previewing'));el.src=url;});
let playing=false,origin=0;document.onclick=()=>{playing=!playing;origin=performance.now();if(playing)tick();};async function tick(){if(!playing)return;await renderAt(((performance.now()-origin)/1000)%TOTAL);requestAnimationFrame(tick);}
</script>'''.replace('__FPS__', str(fps)).replace('__COUNT__', str(total))
    (root / 'render.html').write_text(html)
    print('Interface preview: render.html (click to play actual rendered frames)')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', default=os.environ.get('TV_PROJECT', '.'))
    p.add_argument('--html', action='store_true')
    p.add_argument('--preview', help='Comma-separated timeline seconds; writes QA PNGs')
    args = p.parse_args()
    if args.html:
        write_preview_html(args.root)
        return
    renderer = InterfaceRenderer(args.root)
    if args.preview:
        for text in args.preview.split(','):
            t = float(text)
            if not 0 <= t < renderer.duration:
                raise ValueError('Preview time outside timeline')
            renderer.frame(t).save(renderer.root / 'qa' / f'interface-{t:g}.png')
    else:
        renderer.render_frames()


if __name__ == '__main__':
    main()
