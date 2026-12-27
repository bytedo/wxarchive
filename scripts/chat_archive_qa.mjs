#!/usr/bin/env node
// Offline browser acceptance of the production chat exporter and virtual reader.
// Uses synthetic records, real local PNG/WAV/SILK, an owned profile and dynamic CDP.
import { spawn, execFile } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { promises as fs } from 'node:fs';
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { promisify } from 'node:util';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const widths = [320, 375, 414, 768, 1280, 1440];
const execFileAsync = promisify(execFile);
const sleep = ms => new Promise(done => setTimeout(done, ms));
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const samePath = (a, b) => process.platform === 'win32'
  ? resolve(a).toLowerCase() === resolve(b).toLowerCase() : resolve(a) === resolve(b);

function optionsFor(argv) {
  const options = { browser: 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    python: join(repo, '.venv', 'Scripts', 'python.exe'), output: join(repo, 'work', 'chat-archive-qa') };
  for (let i = 0; i < argv.length; i += 1) {
    if (!['--browser', '--python', '--output'].includes(argv[i]) || !argv[i + 1]) {
      throw new Error('Usage: chat_archive_qa.mjs [--browser path] [--python path] [--output work/chat-archive-qa*]');
    }
    options[argv[i].slice(2)] = resolve(argv[++i]);
  }
  return options;
}

const fixturePython = String.raw`
import base64, datetime as dt, hashlib, html, io, json, sys, wave, zlib
from pathlib import Path
from PIL import Image, ImageDraw
repo, root = map(Path, sys.argv[1:3])
sys.path.insert(0, str(repo))
sys.path.insert(0, str(repo / 'tests'))
from test_chat_archive import source, export, asset
from chat_archive_resources import resource_path
from chat_voice import synthetic_silk_fixture, decode_silk
from test_chat_media_recovery import v2_container
from test_chat_image_conversion import encode_hevc, wxgf
start = int(dt.datetime(2026, 11, 7, 10, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp())
image = Image.new('RGB', (160, 100), '#c4e7ac')
ImageDraw.Draw(image).rectangle((20, 20, 140, 80), fill='#37674d')
image_buffer = io.BytesIO()
image.save(image_buffer, 'PNG')
png = image_buffer.getvalue()
# Fixed 24-frame / 12-fps / 2-second synthetic H.264 Constrained Baseline MP4.
# Generated offline with local FFmpeg 9.0.1:
# ffmpeg -f lavfi -i testsrc2=size=64x48:rate=12:duration=2 -an -c:v libx264
#        -profile:v baseline -level:v 3.0 -pix_fmt yuv420p -movflags +faststart -frames:v 24 fixture.mp4
# A standalone plain-video page confirmed clock advancement before adoption.
mp4 = zlib.decompress(base64.b64decode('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'))
assert hashlib.sha256(mp4).hexdigest() == 'b4be3f88ed3ec902e620e478966b9d5951c00033cfecc0b1172396d1c7ed516e'
raw_image, raw_wxgf = v2_container(png), wxgf(encode_hevc())
silk = synthetic_silk_fixture(bundle_dir=repo)
wav = decode_silk(silk, bundle_dir=repo)
with wave.open(io.BytesIO(wav), 'rb') as reader:
    assert reader.getnframes() == 24000 and reader.getframerate() == 24000
long_text = ('完整长文测试：保留换行。\n' * 180 + '</script><script>globalThis.__chatQaMalicious=1</script>'
             + '<img src="https://evil.invalid/pixel" onerror="globalThis.__chatQaMalicious=1">'
             + '\n' + '长串字符' * 250 + '\n完整长文尾部哨兵{{NAME_ab12cd34}}')
raw_sentinel = '<msg><appmsg><type>5</type><title>链接正文哨兵</title><des>可读说明</des><url>https://example.invalid/read</url><aeskey>qa-raw-only-secret</aeskey></appmsg></msg>'
def records(count, peer):
    result = []
    for i in range(count):
        kind, text = 1, f'合成消息 {i:03d} · 保存完整会话用于离线阅读和分析。'
        if i in (99, 100, 205, 600):
            text += ' 跨页定位哨兵'
        if i == 123:
            text = long_text
        if i == 17:
            kind, text = 49, raw_sentinel
        if i == 560:
            kind, text = 3, '<msg><img length="1234"/></msg>'
        if i == 561:
            kind, text = 34, '<msg><voicemsg voicelength="1000"/></msg>'
        if i == 562:
            kind, text = 3, '<msg><img length="42"/></msg>'
        if i == 563:
            kind, text = 43, '<msg><videomsg/></msg>'
        if i == 564:
            kind, text = 50, '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[通话时长 00:08]]></msg><roomkey>qa-voip-source-key</roomkey><duration>0</duration></VoIPBubbleMsg></voipmsg>'
        if i == 558:
            text = '明天 10 点见。'
        if i == 559:
            text = '好，我把路线发你。'
        if i == 565:
            text = '收到，路上见。'
        stamp = start + (i // 200) * 86400 + (i % 200) * 60
        result.append((str(9007199254740993 + i), kind, i, 'me' if i % 2 else peer, stamp, text, 0))
    return result
def put(product, category, extension, payload):
    digest = hashlib.sha256(payload).hexdigest()
    relative = f'resources/{category}/{digest}.{extension}'
    destination = resource_path(product, relative)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        destination.write_bytes(payload)
    return relative, digest, len(payload)
def resolver(record, product, cancel=None):
    if record['base_type'] == 3 and '42' in record['content']:
        original, original_digest, original_length = put(product, 'images', 'dat', raw_image)
        extra, extra_digest, extra_length = put(product, 'images', 'wxgf', raw_wxgf)
        return [{'kind': 'image', 'status': 'unsupported', 'path': None, 'source_type': 'synthetic',
                 'mime_type': None, 'reason': '尚未取得新版图片密钥，原始缓存已保留。', 'error_code': 'image_key_unavailable',
                 'original_path': original, 'original_sha256': original_digest, 'original_byte_length': original_length,
                 'recovery_sources': [{'path': extra, 'sha256': extra_digest, 'byte_length': extra_length}]}]
    kind = 'voice' if record['base_type'] == 34 else 'video' if record['base_type'] == 43 else 'image'
    category, extension, media = ('voice', 'wav', wav) if kind == 'voice' else ('videos', 'mp4', mp4) if kind == 'video' else ('images', 'png', png)
    relative, digest, length = put(product, category, extension, media)
    result = {'kind': kind, 'status': 'available', 'source_type': 'synthetic', 'path': relative,
              'mime_type': 'audio/wav' if kind == 'voice' else 'video/mp4' if kind == 'video' else 'image/png', 'byte_length': length, 'sha256': digest, 'reason': None}
    if kind == 'voice':
        original, original_digest, original_length = put(product, 'voice', 'silk', silk)
        result.update(original_path=original, original_sha256=original_digest, original_byte_length=original_length)
    elif kind == 'image':
        result.update(width=160, height=100, quality='full_image')
    return [result]
direct_records = records(643, 'peer_a')
group_records = records(243, 'peer_group@chatroom')
def make(peer, rows, group=False):
    item = source(peer, records=rows, title='合成群聊' if group else '林然 · 合成会话', is_group=group, resolve_media=resolver)
    item['participants'][0]['avatar'] = {**item['participants'][1]['avatar'], 'asset_id': asset('red')['id']}
    return item
unknown = make('peer_a', direct_records)
conflicting = make('peer_a', direct_records)
for participant in unknown['participants']:
    participant['is_self'] = None
for participant in conflicting['participants']:
    participant['is_self'] = True
showcase_rows = [
    ('demo-1', 1, 0, 'peer_a', start, '明天上午 10 点见。', 0),
    ('demo-2', 1, 1, 'me', start + 10, '好，我们在哪儿集合？', 0),
    ('demo-3', 1, 2, 'peer_a', start + 20, '河边的咖啡店，路线发你。', 0),
    ('demo-4', 3, 3, 'peer_a', start + 30, '<msg><img length="1234"/></msg>', 0),
    ('demo-5', 1, 4, 'me', start + 40, '看到了，我走这条路。', 0),
    ('demo-6', 50, 5, 'peer_a', start + 50, '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[通话时长 00:08]]></msg><duration>0</duration><roomkey>qa-showcase-private-source</roomkey></VoIPBubbleMsg></voipmsg>', 0),
    ('demo-7', 1, 6, 'me', start + 60, '电话里说好了，路上见。', 0),
]
# Separate rich-feature source: leave all 643/243 fixtures and their order intact.
gif_buffer = io.BytesIO()
gif_frames = [Image.new('RGB', (96, 64), color) for color in ('#dd3d45', '#237bc4')]
gif_frames[0].save(gif_buffer, 'GIF', save_all=True, append_images=gif_frames[1:],
                   duration=[180, 180], loop=0, disposal=2, optimize=False)
gif = gif_buffer.getvalue()
with Image.open(io.BytesIO(gif)) as decoded_gif:
    assert decoded_gif.n_frames == 2
    decoded_gif.seek(0)
    first_frame = decoded_gif.convert('RGB').getpixel((48, 32))
    decoded_gif.seek(1)
    assert decoded_gif.convert('RGB').getpixel((48, 32)) != first_frame
attachment = '合成附件正文\n中文与完整换行。'.encode('utf-8')
def local_stamp(value):
    return int(dt.datetime.fromisoformat(value).timestamp())
def dataitem(kind, content):
    return f'<dataitem datatype="{kind}">{content}</dataitem>'
nested_record = '<recordinfo><datalist>' + ''.join([
    dataitem(1, '<sourcename>转发乙</sourcename><datadesc>双层文字哨兵&lt;b&gt;原样保留&lt;/b&gt;</datadesc>'),
    dataitem(3, '<sourcename>转发乙</sourcename><fromnewmsgid>feature-voice</fromnewmsgid><datafmt>wav</datafmt>'),
    dataitem(8, '<sourcename>转发乙</sourcename><datatitle>嵌套资料.txt</datatitle><datasize>42</datasize>'),
    dataitem(4, '<sourcename>转发乙</sourcename><datafmt>mp4</datafmt>'),
]) + '</datalist></recordinfo>'
outer_record = '<recordinfo><title>双层聊天合集</title><datalist>' + ''.join([
    dataitem(1, '<sourcename>转发甲</sourcename><sourcetime>2026-11-09 12:00:00</sourcetime><datadesc>外层转发正文哨兵</datadesc>'),
    dataitem(2, '<sourcename>转发甲</sourcename><datafmt>png</datafmt>'),
    dataitem(17, '<sourcename>转发甲</sourcename><datatitle>内层合集</datatitle><recordxml>' + html.escape(nested_record) + '</recordxml>'),
    dataitem(37, '<sourcename>转发甲</sourcename><datafmt>gif</datafmt>'),
]) + '</datalist></recordinfo>'
feature_link = '<msg><appmsg><type>5</type><title>分享标题&lt;script&gt;字面文本&lt;/script&gt;</title><des>分享说明&lt;img src="https://evil.invalid/card" onerror="globalThis.__chatQaMalicious=1"&gt;</des><sourcedisplayname>合成来源</sourcedisplayname><url>https://example.invalid/features?q=synthetic&amp;x=1</url><aeskey>qa-feature-private-key</aeskey></appmsg></msg>'
feature_mini = lambda kind, name: '<msg><appmsg><type>' + str(kind) + '</type><title>' + name + '</title><des>消息中的分享摘要</des><sourcedisplayname>合成小程序</sourcedisplayname><weappinfo><username>synthetic@app</username><pagepath>pages/test?scene=synthetic</pagepath><appid>qa-feature-private-appid</appid></weappinfo></appmsg></msg>'
feature_quote = '<msg><appmsg><type>57</type><title>回复正文哨兵</title><refermsg><type>1</type><displayname>林然</displayname><content>引用原文&lt;em&gt;仍是文字&lt;/em&gt;</content><svrid>qa-feature-private-reference</svrid></refermsg></appmsg></msg>'
feature_forward = '<msg><appmsg><type>19</type><title>双层聊天合集</title><recorditem>' + html.escape(outer_record) + '</recorditem><aeskey>qa-forward-private-key</aeskey></appmsg></msg>'
feature_rows = [
    ('feature-link', 49, 0, 'feature_peer', local_stamp('2026-11-07T23:59:59+08:00'), feature_link, 0),
    ('feature-mini33', 49, 1, 'me', local_stamp('2026-11-08T00:00:00+08:00'), feature_mini(33, '小程序33哨兵'), 0),
    ('feature-mini36', 49, 2, 'feature_peer', local_stamp('2026-11-08T17:00:00+00:00'), feature_mini(36, '小程序36哨兵'), 0),
    ('feature-quote', 49, 3, 'me', local_stamp('2026-11-09T23:59:59+08:00'), feature_quote, 0),
    ('feature-gif', 47, 4, 'feature_peer', local_stamp('2026-11-10T00:00:00+08:00'), '<msg><emoji md5="' + hashlib.md5(gif).hexdigest() + '"/></msg>', 0),
    ('feature-file', 49, 5, 'me', local_stamp('2026-11-08T12:00:00+08:00'), '<msg><appmsg><type>6</type><title>合成资料.txt</title><appattach><totallen>' + str(len(attachment)) + '</totallen></appattach></appmsg></msg>', 0),
    ('feature-forward', 49, 6, 'feature_peer', local_stamp('2026-11-09T12:00:00+08:00'), feature_forward, 0),
    ('feature-unknown', 1, 7, 'feature_peer', 0, '未知时间0哨兵', 0),
]
feature_resolve_calls = {}
def feature_asset(product, kind, payload, category, extension, mime, path=None):
    relative, digest, length = put(product, category, extension, payload)
    value = {'kind': kind, 'status': 'available', 'source_type': 'synthetic', 'path': relative,
             'mime_type': mime, 'byte_length': length, 'sha256': digest, 'reason': None}
    if kind in ('image', 'sticker'):
        value.update(width=96 if extension == 'gif' else 160, height=64 if extension == 'gif' else 100, quality='full_image')
    if path is not None:
        value['forward_item_path'] = path
    return value
def feature_resolver(record, product, cancel=None):
    identifier = record['server_id']
    feature_resolve_calls[identifier] = feature_resolve_calls.get(identifier, 0) + 1
    if identifier == 'feature-gif':
        return [feature_asset(product, 'sticker', gif, 'stickers', 'gif', 'image/gif')]
    if identifier == 'feature-file':
        return [feature_asset(product, 'file', attachment, 'files', 'txt', 'application/octet-stream')]
    if identifier == 'feature-forward':
        return [feature_asset(product, kind, payload, category, extension, mime, path) for kind, payload, category, extension, mime, path in [
            ('image', png, 'images', 'png', 'image/png', [1]),
            ('voice', wav, 'voice', 'wav', 'audio/wav', [2, 1]),
            ('file', attachment, 'files', 'txt', 'application/octet-stream', [2, 2]),
            ('video', mp4, 'videos', 'mp4', 'video/mp4', [2, 3]),
            ('sticker', gif, 'stickers', 'gif', 'image/gif', [3]),
        ]]
    raise AssertionError('unexpected rich feature media resolution: ' + identifier)
features = make('feature_peer', feature_rows)
features['resolve_media'] = feature_resolver
generated = {}
for name, item, params in [
    ('direct', make('peer_a', direct_records), {}),
    ('group', make('peer_group@chatroom', group_records, True), {}),
    ('conversation', make('peer_b', records(643, 'peer_b')), {}),
    ('revision', make('peer_a', direct_records), {'cache': {'revision': 'rev-2', 'account_id': 'account:test', 'source_generation': 1, 'synthetic': True}}),
    ('export_time', make('peer_a', direct_records), {'exported_at': '2026-11-09T10:00:01+08:00'}),
    ('account', make('peer_a', direct_records), {'account': {'id': 'account:other', 'source_username': 'me', 'title': '另一合成账号', 'synthetic': True}}),
    ('unknown', unknown, {'exported_at': '2026-11-09T10:00:02+08:00'}),
    ('conflicting', conflicting, {'exported_at': '2026-11-09T10:00:03+08:00'}),
    ('showcase', make('peer_a', showcase_rows), {'formats': ('html',), 'exported_at': '2026-11-22T10:00:00+08:00'}),
    ('features', features, {'exported_at': '2026-11-22T10:00:01+08:00'}),
]:
    result = export(root / name, [item], **params)
    generated[name] = {'page': result['html_path'], 'json': result['json_path'], 'product': result['path'], 'counts': result['counts'], 'resources': result['resources']}
expected = {'direct_count': 643, 'group_count': 243, 'long_text': long_text, 'long_index': 123,
            'raw_sentinel': raw_sentinel, 'search_indices': [99, 100, 205, 600],
            'date': '2026-11-08', 'date_index': 200, 'image_index': 560, 'voice_index': 561,
            'png_sha256': hashlib.sha256(png).hexdigest(), 'silk_sha256': hashlib.sha256(silk).hexdigest(), 'wav_sha256': hashlib.sha256(wav).hexdigest(),
            'video_sha256': hashlib.sha256(mp4).hexdigest(), 'raw_image_sha256': hashlib.sha256(raw_image).hexdigest(),
            'raw_wxgf_sha256': hashlib.sha256(raw_wxgf).hexdigest(),
            'feature_count': len(feature_rows), 'feature_raw': [row[5] for row in feature_rows],
            'feature_ids': [row[0] for row in feature_rows], 'feature_resolve_calls': feature_resolve_calls,
            'gif_sha256': hashlib.sha256(gif).hexdigest(), 'gif_frames': 2,
            'attachment_sha256': hashlib.sha256(attachment).hexdigest(),
            'feature_link_href': 'https://example.invalid/features?q=synthetic&x=1',
            'feature_forward_paths': [[1], [2, 1], [2, 2], [2, 3], [3]],
            'direct_raw': [row[5] for row in direct_records], 'direct_ids': [row[0] for row in direct_records]}
expected_path = root / 'expected.json'
expected_path.write_text(json.dumps(expected, ensure_ascii=False), encoding='utf-8')
source_names = ['chat_archive.py', 'chat_archive_formats.py', 'chat_archive_cards.py', 'chat_archive_resources.py', 'chat_forward_media.py', 'chat_content.py', 'chat_export.py', 'chat_voice.py', 'chat_media.py', 'chat_media_open.py', 'chat_cache.py', 'chat_profiles.py', 'desktop_chat.py', 'desktop_worker.py', 'chat_media_index.py', 'chat_image_key.py', 'chat_image_conversion.py']
print(json.dumps({'exports': generated, 'expected': str(expected_path),
                  'source_sha256': {name: hashlib.sha256((repo / 'backend' / name).read_bytes()).hexdigest() for name in source_names}}, ensure_ascii=False))
`;

class CDP {
  constructor(url) {
    this.socket = new WebSocket(url);
    this.pending = new Map();
    this.listeners = new Set();
    this.nextId = 1;
    this.ready = new Promise((done, fail) => {
      this.socket.addEventListener('open', done, { once: true });
      this.socket.addEventListener('error', () => fail(new Error('Owned CDP connection failed')), { once: true });
    });
    this.socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      const waiter = this.pending.get(message.id);
      if (waiter) {
        this.pending.delete(message.id);
        clearTimeout(waiter.timer);
        if (message.error) waiter.fail(new Error(waiter.method + ': ' + message.error.message));
        else waiter.done(message.result);
      } else if (message.method) {
        for (const listener of this.listeners) listener(message);
      }
    });
    this.socket.addEventListener('close', () => {
      for (const waiter of this.pending.values()) {
        clearTimeout(waiter.timer);
        waiter.fail(new Error('Owned CDP connection closed'));
      }
      this.pending.clear();
    });
  }
  async send(method, params = {}, sessionId) {
    await this.ready;
    return new Promise((done, fail) => {
      const id = this.nextId++;
      const timer = setTimeout(() => { this.pending.delete(id); fail(new Error('CDP timed out: ' + method)); }, 15000);
      this.pending.set(id, { method, done, fail, timer });
      this.socket.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
    });
  }
  onEvent(listener) { this.listeners.add(listener); }
  close() { this.socket.close(); }
}

async function eventually(probe, description, timeout = 10000) {
  const deadline = Date.now() + timeout;
  let lastError;
  while (Date.now() < deadline) {
    try { const result = await probe(); if (result) return result; } catch (error) { lastError = error; }
    await sleep(50);
  }
  throw new Error(description + (lastError ? ': ' + lastError.message : ''));
}

async function run(options) {
  const work = await fs.realpath(join(repo, 'work'));
  const output = resolve(options.output);
  const child = relative(work, output);
  const parts=child.split(sep);
  if (!child || isAbsolute(child) || child.startsWith('..')
      || !(parts[0].startsWith('chat-archive-qa')
        || /^chat-(?:rich-records|media-recovery)-[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}$/.test(parts[0])&&parts[1]==='web-qa')) {
    throw new Error('QA output must stay in this workspace work/chat-archive-qa* or the dated chat QA web-qa directory');
  }
  await fs.mkdir(output, { recursive: true });
  if (!samePath(await fs.realpath(output), output)) throw new Error('QA output redirects through a symlink');
  const runRoot = await fs.mkdtemp(join(output, 'run-'));
  const fixtureRoot = join(runRoot, 'fixture');
  await fs.mkdir(fixtureRoot);
  const reportPath = join(runRoot, 'report.json');
  const report = { started_at: new Date().toISOString(), ok: false, synthetic_only: true,
    script_sha256: hash(await fs.readFile(fileURLToPath(import.meta.url))),
    run_directory: runRoot, report_path: reportPath, widths, checks: [], viewports: [], screenshots: [],
    javascript_errors: [], remote_requests: [], local_requests: [] };
  const check = (name, pass, actual, expected) => {
    const item = { name, pass: Boolean(pass), actual, ...(expected === undefined ? {} : { expected }) };
    report.checks.push(item);
    if (!item.pass) console.error('FAIL ' + name + ': ' + JSON.stringify(actual));
  };
  let profile, profileToken, chrome, cdp, exitPromise;
  try {
    const generated = await execFileAsync(options.python, ['-B', '-c', fixturePython, repo, fixtureRoot], {
      cwd: repo, windowsHide: true, timeout: 60000, maxBuffer: 4 * 1024 * 1024,
      encoding: 'utf8', env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
    });
    const fixture = JSON.parse(generated.stdout.trim());
    const expected = JSON.parse(await fs.readFile(fixture.expected, 'utf8'));
    const json = JSON.parse(await fs.readFile(fixture.exports.direct.json, 'utf8'));
    const groupJSON = JSON.parse(await fs.readFile(fixture.exports.group.json, 'utf8'));
    report.generation = fixture;
    report.fixture_sha256 = hash(await fs.readFile(fixture.exports.direct.page));
    check('direct JSON preserves all 643 exact string IDs and raw content', json.messages.length===643 && json.messages.every((record,index)=>record.server_id===expected.direct_ids[index] && record.content===expected.direct_raw[index]), json.messages.length,643);
    check('group JSON contains 243 original-order records',groupJSON.messages.length===243&&groupJSON.display_messages.every((record,index)=>record.record_index===index),groupJSON.messages.length,243);
    check('JSON presentation retains exact source-order record indexes',json.display_messages.length===643&&json.display_messages.every((entry,index)=>entry.record_index===index&&entry.message_id===expected.direct_ids[index]),json.display_messages.length,643);
    const directHTML=await fs.readFile(fixture.exports.direct.page,'utf8');
    const readerMetadata=JSON.parse(/id="archive-metadata">([\s\S]*?)<\/script>/.exec(directHTML)[1]);
    const readingEntries=[...directHTML.matchAll(/class="message-chunk">([\s\S]*?)<\/script>/g)].flatMap(match=>JSON.parse(match[1]));
    check('HTML metadata contains only conversation people and isolated reading preference',Object.keys(readerMetadata).sort().join(',')==='conversation,message_count,participants,preference_key,self_id'&&readerMetadata.self_id==='person-1'&&readerMetadata.participants.every(person=>Object.keys(person).sort().join(',')==='avatar_path,display_name,id'),Object.keys(readerMetadata));
    check('HTML excludes source XML private profile data and diagnostic record fields',readingEntries.length===643&&readingEntries.every(entry=>!('message_id' in entry)&&!('content' in entry.record)&&!('server_id' in entry.record)&&!('raw_content_b64' in entry.record))&&!directHTML.includes('qa-raw-only-secret')&&!directHTML.includes('qa-voip-source-key'),readingEntries.length,643);
    check('HTML media excludes recovery sources hashes and detailed failures',readingEntries.every(entry=>(entry.record.media_assets||[]).every(asset=>!('original_path' in asset)&&!('sha256' in asset)&&!('reason' in asset)&&!('recovery_sources' in asset))),true);
    check('all products use independent conversation-name and datetime directories',Object.entries(fixture.exports).every(([kind,item])=>/2026-11-(?:07|09|22)_\d{2}-\d{2}-\d{2}$/.test(basename(item.product))),Object.fromEntries(Object.entries(fixture.exports).map(([kind,item])=>[kind,basename(item.product)])));
    for(const [kind,item] of Object.entries(fixture.exports)){
      let valid=true;
      for(const resource of item.resources){valid &&= hash(await fs.readFile(isAbsolute(resource.path)?resource.path:join(item.product,resource.path)))===resource.sha256;}
      check(`export ${kind} resources match their content hashes`,valid,item.resources.length);
    }
    const voiceAsset=json.messages[561].media_assets[0];
    const imageAsset=json.messages[560].media_assets[0];
    check('JSON exports original SILK alongside derived WAV checksums',voiceAsset.sha256===expected.wav_sha256&&voiceAsset.original_sha256===expected.silk_sha256,voiceAsset);
    check('JSON exports actual PNG dimensions and checksum',imageAsset.sha256===expected.png_sha256&&imageAsset.width===160&&imageAsset.height===100,imageAsset);
    const featureJSON=JSON.parse(await fs.readFile(fixture.exports.features.json,'utf8'));
    const featureHTML=await fs.readFile(fixture.exports.features.page,'utf8');
    check('rich-feature fixture keeps independent original records and exact raw XML',featureJSON.messages.length===expected.feature_count&&featureJSON.messages.every((record,index)=>record.server_id===expected.feature_ids[index]&&record.content===expected.feature_raw[index]),featureJSON.messages.length,expected.feature_count);
    check('rich-feature media recovers each eligible record once across both exports',Object.keys(expected.feature_resolve_calls).sort().join(',')==='feature-file,feature-forward,feature-gif'&&Object.values(expected.feature_resolve_calls).every(count=>count===1),expected.feature_resolve_calls);
    check('forward attachments retain exact safe nested association paths',JSON.stringify(featureJSON.messages[6].media_assets.map(asset=>asset.forward_item_path))===JSON.stringify(expected.feature_forward_paths),featureJSON.messages[6].media_assets.map(asset=>asset.forward_item_path),expected.feature_forward_paths);
    check('real two-frame GIF bytes and attachment remain in resource inventory',expected.gif_frames===2&&featureJSON.messages[4].media_assets[0].sha256===expected.gif_sha256&&featureJSON.messages[5].media_assets[0].sha256===expected.attachment_sha256,{gif:featureJSON.messages[4].media_assets[0],file:featureJSON.messages[5].media_assets[0]});
    check('rich HTML excludes protocol keys identifiers and technical XML',!['qa-feature-private-key','qa-feature-private-appid','qa-feature-private-reference','qa-forward-private-key','<appmsg>','<recordinfo>'].some(secret=>featureHTML.includes(secret)),true);
    profile = await fs.mkdtemp(join(runRoot, 'chrome-profile-'));
    profileToken = randomUUID();
    await fs.writeFile(join(profile, '.chat-qa-owner.json'), JSON.stringify({ token: profileToken, profile }));
    let launchError, launchLog = '';
    chrome = spawn(options.browser, [
      '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
      '--disable-background-timer-throttling', '--disable-renderer-backgrounding', '--disable-backgrounding-occluded-windows',
      '--disable-background-networking', '--disable-component-update', '--disable-sync', '--autoplay-policy=no-user-gesture-required',
      '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
      `--user-data-dir=${profile}`, 'about:blank',
    ], { windowsHide: true, stdio: ['ignore', 'ignore', 'pipe'] });
    chrome.stderr.setEncoding('utf8');
    chrome.stderr.on('data', chunk => { launchLog = (launchLog + chunk).slice(-4000); });
    chrome.on('error', error => { launchError = error; });
    exitPromise = new Promise(done => chrome.once('exit', (code, signal) => done({ code, signal })));
    const endpoint = await eventually(async () => {
      if (launchError) throw launchError;
      if (chrome.exitCode !== null) throw new Error('Owned Chrome exited: ' + launchLog);
      const lines = (await fs.readFile(join(profile, 'DevToolsActivePort'), 'utf8')).trim().split(/\r?\n/);
      const port = Number(lines[0]);
      return Number.isInteger(port) && port > 0 && /^\/devtools\/browser\/[a-z0-9-]+$/i.test(lines[1])
        ? { port, url: `ws://127.0.0.1:${port}${lines[1]}` } : false;
    }, 'Owned Chrome did not expose a dynamic CDP endpoint');
    report.process = { pid: chrome.pid, dynamic_port: endpoint.port, profile, windows_hidden: true };
    cdp = new CDP(endpoint.url);
    report.browser_version = await cdp.send('Browser.getVersion');
    const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
    const send = (method, params = {}) => cdp.send(method, params, sessionId);
    cdp.onEvent(message => {
      if (message.sessionId !== sessionId) return;
      if (message.method === 'Runtime.exceptionThrown') report.javascript_errors.push(message.params.exceptionDetails.exception?.description || message.params.exceptionDetails.text);
      else if (message.method === 'Runtime.consoleAPICalled' && message.params.type === 'error') report.javascript_errors.push(message.params.args.map(arg => arg.value ?? arg.description).join(' '));
      else if (message.method === 'Log.entryAdded' && message.params.entry.level === 'error') report.javascript_errors.push(message.params.entry.text);
      else if (message.method === 'Network.requestWillBeSent') {
        const request = { url: message.params.request.url, type: message.params.type };
        (/^(?:https?|wss?|ftp):/i.test(request.url) ? report.remote_requests : report.local_requests).push(request);
      }
    });
    for (const method of ['Page.enable', 'Runtime.enable', 'Log.enable', 'Network.enable']) await send(method);
    await send('Page.bringToFront');
    await send('Network.emulateNetworkConditions', { offline: true, latency: 0, downloadThroughput: 0, uploadThroughput: 0 });
    report.offline_network_emulation = true;
    const evaluate = async expression => {
      const value = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
      if (value.exceptionDetails) throw new Error(value.exceptionDetails.exception?.description || value.exceptionDetails.text);
      return value.result.value;
    };
    const metrics = () => evaluate(`(()=>{const reader=document.querySelector('#chat-scroll'),stream=document.querySelector('#messages'),box=reader.getBoundingClientRect(),articles=[...stream.querySelectorAll('article.message')],visible=articles.find(e=>{const r=e.getBoundingClientRect();return r.bottom>box.top&&r.top<box.bottom});return {width:innerWidth,height:innerHeight,scrollWidth:document.documentElement.scrollWidth,start:Number(stream.dataset.windowStart),end:Number(stream.dataset.windowEnd),total:Number(stream.dataset.total),filteredTotal:Number(stream.dataset.filteredTotal),dateFrom:stream.dataset.dateFrom,dateTo:stream.dataset.dateTo,indices:articles.map(e=>Number(e.dataset.recordIndex)),readerHeight:reader.clientHeight,scrollTop:reader.scrollTop,scrollHeight:reader.scrollHeight,anchor:visible?{index:Number(visible.dataset.recordIndex),top:visible.getBoundingClientRect().top-box.top}:null,state:document.querySelector('#search-state').textContent,previousHidden:document.querySelector('#previous-match').hidden,nextHidden:document.querySelector('#next-match').hidden,previousDisabled:document.querySelector('#previous-match').disabled,nextDisabled:document.querySelector('#next-match').disabled,query:document.querySelector('#query').value,hash:location.hash,outgoing:stream.querySelectorAll('.outgoing').length,malicious:globalThis.__chatQaMalicious??null,overflow:[...document.querySelectorAll('h1,input,button,select,.bubble,.message-body,.media,.media-original,.tools,pre,.message-card,.forward-items,.range-controls')].filter(e=>e.getClientRects().length).filter(e=>{const r=e.getBoundingClientRect();return r.left< -1||r.right>innerWidth+1}).map(e=>e.tagName+':'+e.className)};})()`);
    const navigate = async (kind='direct') => {
      await send('Page.navigate', {url:pathToFileURL(fixture.exports[kind].page).href});
      const count=kind==='group'?243:kind==='showcase'?7:kind==='features'?expected.feature_count:643;
      await eventually(()=>evaluate(`document.querySelector('#messages')?.dataset.windowEnd==='${count}'`),'Archive '+kind+' did not initialize');
    };
    const frame = () => evaluate('new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)))');
    const shot = async (name) => {
      const image=await send('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
      const path=join(runRoot,name+'.png');await fs.writeFile(path,Buffer.from(image.data,'base64'));report.screenshots.push({name,path});
    };
    const search = async query => {
      await evaluate(`document.querySelector('#query').value=${JSON.stringify(query)};document.querySelector('#search-form').requestSubmit()`);
      await eventually(()=>evaluate("!document.querySelector('#search-state').textContent.startsWith('正在查找')"),'Search did not settle');
    };
    const latest = async () => {await evaluate("document.querySelector('#latest').click()");await frame();};
    const applyRange = async (from, to, count) => {
      await evaluate(`document.querySelector('#range-settings').open=true;document.querySelector('#date-from').value=${JSON.stringify(from)};document.querySelector('#date-to').value=${JSON.stringify(to)};document.querySelector('#range-apply').click()`);
      await eventually(()=>evaluate(`!document.querySelector('#range-apply').disabled&&document.querySelector('#messages').dataset.filteredTotal==='${count}'&&document.querySelector('#messages').dataset.dateFrom===${JSON.stringify(from)}&&document.querySelector('#messages').dataset.dateTo===${JSON.stringify(to)}`),'Applied date range did not settle');
      await frame();return metrics();
    };
    const clearRange = async () => {await evaluate("document.querySelector('#range-clear').click()");await frame();return metrics();};
    const shift = async (direction, step, count=643, sourceIndices=null) => {
      await evaluate(`document.querySelector('#chat-scroll').scrollTop=${direction==='backward'?'1':"document.querySelector('#chat-scroll').scrollHeight-document.querySelector('#chat-scroll').clientHeight-1"}`);
      await frame();
      const before=await metrics();
      await sleep(80);
      const programmatic=await metrics();
      check(`scroll ${direction} ${step} programmatic positioning alone does not load`,before.start===programmatic.start&&before.end===programmatic.end,{start:programmatic.start,end:programmatic.end});
      const rect=await evaluate("(()=>{const r=document.querySelector('#chat-scroll').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+Math.min(r.height/2,150)};})()");
      await send('Input.dispatchMouseEvent',{type:'mouseWheel',x:rect.x,y:rect.y,deltaX:0,deltaY:direction==='backward'?-1:1});
      const targetStart=direction==='backward'?Math.max(0,before.start-100):Math.max(before.start,Math.min(count,before.end+100)-300);
      const targetEnd=direction==='backward'?Math.min(before.end,targetStart+300):Math.min(count,before.end+100);
      await eventually(async()=>{const m=await metrics();return m.start===targetStart&&m.end===targetEnd;},'Actual '+direction+' wheel did not load adjacent window');
      await frame();
      const after=await metrics();
      check(`scroll ${direction} ${step} real wheel loads adjacent ordered bounded window`,after.start===targetStart&&after.end===targetEnd&&after.indices.length<=300&&after.indices.every((n,i)=>n===(sourceIndices?sourceIndices[after.start+i]:after.start+i)),{start:after.start,end:after.end,dom:after.indices.length,firstSource:after.indices[0],lastSource:after.indices.at(-1)},{start:targetStart,end:targetEnd});
      const anchor=await evaluate(`(()=>{const e=document.querySelector('#record-${before.anchor.index}'),r=document.querySelector('#chat-scroll').getBoundingClientRect();return e?{index:Number(e.dataset.recordIndex),top:e.getBoundingClientRect().top-r.top}:null;})()`);
      check(`scroll ${direction} ${step} visible anchor keeps its position`,anchor&&Math.abs(anchor.top-before.anchor.top)<=4,{before:before.anchor,after:anchor});
      await sleep(100);
      const settled=await metrics();
      check(`scroll ${direction} ${step} edge load has no cascade`,settled.start===after.start&&settled.end===after.end,{start:settled.start,end:settled.end});
      return after;
    };
    await send('Emulation.setDeviceMetricsOverride',{width:1280,height:800,deviceScaleFactor:1,mobile:false});
    await navigate();
    let current=await metrics();
    check('direct starts with latest 100 of 643 records',current.start===543&&current.end===643&&current.indices.length===100,current);
    check('direct uses confirmed self for right bubbles and keeps settings collapsed',current.outgoing===50&&await evaluate("document.querySelector('#self-picker').textContent.includes('谁是我')&&document.querySelector('#self-select').value==='person-1'&&!document.querySelector('#display-settings').open"),current.outgoing,50);
    check('chat displays no raw details profile panels JSON or recovery links',await evaluate("!document.querySelector('#messages details')&&!document.querySelector('pre')&&!document.querySelector('.profile-details')&&!document.querySelector('a[href=\"messages.json\"]')&&!document.querySelector('.media-original')"),true);
    check('no manual pagination controls remain',await evaluate("!document.querySelector('#previous-page')&&!document.querySelector('#next-page')"),true);
    await evaluate("document.querySelector('#display-settings').open=true;document.querySelector('#self-select').value='person-0';document.querySelector('#self-select').dispatchEvent(new Event('change',{bubbles:true}))");
    check('chosen self changes only its rows to right',await evaluate("[...document.querySelectorAll('#messages article')].every(e=>e.classList.contains('outgoing')===(e.dataset.senderId==='person-0'))&&document.querySelector('#self-state').textContent.includes('已选择')"),true);
    await navigate();
    check('chosen identity persists on reload',await evaluate("document.querySelector('#self-select').value==='person-0'&&document.querySelectorAll('#messages .outgoing').length===50"),true);
    for(const kind of ['conversation','revision','export_time','account']){
      await navigate(kind);
      check(`identity storage is isolated by ${kind}`,await evaluate("document.querySelector('#self-select').value==='person-1'&&document.querySelectorAll('#messages .outgoing').length===50"),true);
    }
    await navigate();
    check('isolated exports preserve original selected identity',await evaluate("document.querySelector('#self-select').value==='person-0'"),true);
    await evaluate("document.querySelector('#reset-self').click()");
    check('reset identity restores confirmed-self presentation',await evaluate("document.querySelector('#self-select').value==='person-1'&&document.querySelectorAll('#messages .outgoing').length===50"),true);
    await navigate();
    check('reset identity persists on reload',await evaluate("document.querySelector('#self-select').value==='person-1'&&document.querySelectorAll('#messages .outgoing').length===50"),true);
    await evaluate("document.querySelector('#self-select').value='';document.querySelector('#self-select').dispatchEvent(new Event('change',{bubbles:true}))");
    check('explicit all-left selection overrides the confirmed identity',await evaluate("document.querySelector('#self-select').value===''&&document.querySelectorAll('#messages .outgoing').length===0"),true);
    await navigate();
    check('explicit all-left selection persists on reload',await evaluate("document.querySelector('#self-select').value===''&&document.querySelectorAll('#messages .outgoing').length===0"),true);
    await evaluate("document.querySelector('#reset-self').click()");
    check('reset after all-left returns to the confirmed identity',await evaluate("document.querySelector('#self-select').value==='person-1'&&document.querySelectorAll('#messages .outgoing').length===50"),true);
    for(const kind of ['unknown','conflicting']){
      await navigate(kind);
      check(`${kind} identity defaults all messages left`,await evaluate("document.querySelector('#self-select').value===''&&document.querySelectorAll('#messages .outgoing').length===0&&JSON.parse(document.querySelector('#archive-metadata').textContent).self_id===null"),true);
    }
    await navigate();
    for(const width of widths){
      await send('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:false});await frame();
      current=await metrics();report.viewports.push(current);
      check(`viewport ${width} has no horizontal overflow`,current.scrollWidth<=width+1&&current.overflow.length===0,{width:current.width,scrollWidth:current.scrollWidth,overflow:current.overflow});
      check(`viewport ${width} preserves latest 100 and usable reader`,current.start===543&&current.end===643&&current.indices.length===100&&current.readerHeight>220,{dom:current.indices.length,readerHeight:current.readerHeight});
      const audioLayout=await evaluate("(()=>{const audio=document.querySelector('#record-561 audio').getBoundingClientRect(),body=document.querySelector('#record-561 .message-body').getBoundingClientRect();return {width:audio.width,left:audio.left,right:audio.right,bodyWidth:body.width,bodyLeft:body.left,bodyRight:body.right,viewport:innerWidth};})()");
      check(`viewport ${width} real WAV controls remain usable and contained`,audioLayout.width>=200&&audioLayout.width<=audioLayout.bodyWidth+1&&audioLayout.left>=audioLayout.bodyLeft-1&&audioLayout.right<=audioLayout.bodyRight+1&&audioLayout.right<=width+1,audioLayout);
      if(width===375||width===1440){await evaluate("document.querySelector('#record-560').scrollIntoView({block:'center'})");await frame();await shot('chat-media-'+width);}
    }
    await send('Emulation.setDeviceMetricsOverride',{width:1280,height:800,deviceScaleFactor:1,mobile:false});await latest();
    for(let step=1;step<=6;step++)current=await shift('backward',step);
    check('real backward scrolling reaches record zero after eviction',current.start===0&&current.end===300,{start:current.start,end:current.end});
    for(let step=1;step<=4;step++)current=await shift('forward',step);
    check('real forward scrolling reaches latest after eviction',current.start===343&&current.end===643,{start:current.start,end:current.end});
    await latest();
    check('latest resets to final 100 and clears query and date locator',await evaluate("document.querySelector('#messages').dataset.windowStart==='543'&&document.querySelector('#query').value===''&&document.querySelector('#date').value===''"),true);
    await search('跨页定位哨兵');
    for(let position=0;position<expected.search_indices.length;position++){
      if(position)await evaluate("document.querySelector('#next-match').click()");await frame();current=await metrics();
      check(`global search match ${position+1} reaches original record`,current.hash==='#record-'+expected.search_indices[position]&&current.indices.includes(expected.search_indices[position])&&current.state.includes(`${position+1} / 4`),{hash:current.hash,state:current.state});
    }
    await evaluate("document.querySelector('#previous-match').click()");
    check('previous search match moves backward',await evaluate("location.hash==='#record-205'"),true);
    await evaluate("document.querySelector('#query').value='';document.querySelector('#query').dispatchEvent(new Event('input',{bubbles:true}));document.querySelector('#query').dispatchEvent(new Event('search',{bubbles:true}))");
    const clear=await metrics();await evaluate("document.querySelector('#next-match').click()");current=await metrics();
    check('native input clear removes stale matches and navigation',clear.query===''&&clear.previousHidden&&clear.nextHidden&&clear.previousDisabled&&clear.nextDisabled&&clear.state===''&&current.hash===clear.hash,clear);
    await evaluate("document.querySelector('#query').value='跨页定位哨兵';document.querySelector('#search-form').requestSubmit();document.querySelector('#query').value='';document.querySelector('#query').dispatchEvent(new Event('input',{bubbles:true}))");await sleep(80);current=await metrics();
    check('clearing input cancels in-flight global search',current.query===''&&current.nextHidden&&current.previousHidden&&current.state==='',current);
    await search('qa-raw-only-secret');current=await metrics();
    check('protocol-only raw fields are excluded from readable search',current.state==='没有匹配的可读内容。'&&current.nextDisabled,current.state);
    await search('链接正文哨兵');
    check('readable XML search finds escaped link card title description and safe click href',await evaluate("(()=>{const a=document.querySelector('#record-17 .link-card');return location.hash==='#record-17'&&!document.querySelector('#record-17 .bubble')&&a.querySelector('.card-title').textContent==='链接正文哨兵'&&a.querySelector('.card-title').childElementCount===0&&a.querySelector('.card-text').textContent==='可读说明'&&a.getAttribute('href')==='https://example.invalid/read'&&a.target==='_blank'&&a.rel.includes('noopener')&&a.rel.includes('noreferrer');})()"),true);
    await search('完整长文尾部哨兵');
    check('full long Unicode and literal HTML remain inert in text',await evaluate(`document.querySelector('#record-123 .bubble').textContent===${JSON.stringify(expected.long_text)}&&document.querySelector('#record-123 .bubble').childElementCount===0&&globalThis.__chatQaMalicious===undefined`),true);
    check('long messages remain complete without a source-data disclosure',await evaluate("!document.querySelector('#record-123 details')&&!document.querySelector('#record-123 pre')"),true);
    check('rendered message identifiers use only local reader positions',await evaluate("document.querySelector('#record-123').dataset.senderId==='person-1'&&!document.querySelector('#record-123').hasAttribute('data-message-id')&&!document.querySelector('#record-123').hasAttribute('data-sender-username')"),true);
    current=await metrics();check('complete long text has no horizontal overflow',current.scrollWidth<=current.width+1&&current.overflow.length===0,current.overflow);
    await evaluate(`document.querySelector('#date').value=${JSON.stringify(expected.date)};document.querySelector('#date').dispatchEvent(new Event('change',{bubbles:true}))`);current=await metrics();
    check('date locates first source-order record and clears search controls',current.hash==='#record-200'&&current.state.includes('完整会话仍保留')&&current.nextHidden&&current.previousHidden,current);
    await evaluate("document.querySelector('#date').value='1999-01-01';document.querySelector('#date').dispatchEvent(new Event('change',{bubbles:true}))");
    check('missing date explains empty result',await evaluate("document.querySelector('#search-state').textContent==='所选日期没有消息。'"),true);
    await latest();
    await evaluate("document.querySelector('#record-560').scrollIntoView({block:'center'})");
    await eventually(()=>evaluate("document.querySelector('#record-560 img.media').complete&&document.querySelector('#record-560 img.media').naturalWidth===160"),'Actual PNG did not decode');
    check('PNG media is decoded from a local content-addressed resource',await evaluate("document.querySelector('#record-560 img.media').naturalHeight===100&&/^resources\\/images\\/[a-f0-9]{64}\\.png$/.test(document.querySelector('#record-560 img.media').getAttribute('src'))"),true);
    check('recovered image is the message without duplicate image placeholder',await evaluate("!document.querySelector('#record-560 .bubble')&&!document.querySelector('#record-560 .media-placeholder')"),true);
    await evaluate("document.querySelector('#record-560 .media-open').click()");
    await eventually(()=>evaluate("document.querySelector('#media-preview').open&&document.querySelector('#preview-image').naturalWidth===160"),'PNG preview did not open');
    check('clicking image opens real local PNG dialog',await evaluate("document.querySelector('#media-preview').open&&document.querySelector('#preview-image').naturalHeight===100"),true);await shot('image-dialog');
    await evaluate("document.querySelector('#preview-close').click()");check('image dialog closes without losing chat position',await evaluate("!document.querySelector('#media-preview').open&&!!document.querySelector('#record-560')"),true);
    await eventually(()=>evaluate("document.querySelector('#record-561 audio').readyState>=1"),'WAV metadata did not load');
    const voice=await evaluate("(()=>{const a=document.querySelector('#record-561 audio');return {duration:a.duration,readyState:a.readyState,src:a.getAttribute('src'),controls:a.controls};})()");
    check('WAV metadata exposes playable one-second audio',voice.readyState>=1&&Math.abs(voice.duration-1)<0.001&&voice.src==='resources/voice/'+expected.wav_sha256+'.wav',voice);
    check('voice presents playback controls without source download clutter',voice.controls&&await evaluate("!document.querySelector('#record-561 .media-original')&&!document.querySelector('#record-561 .bubble')"),voice);
    await evaluate("window.__qaAudio=document.querySelector('#record-561 audio');window.__qaAudio.play()");
    await eventually(()=>evaluate("__qaAudio.currentTime>0.05&&!__qaAudio.error"),'Actual WAV playback did not advance');
    const playback=await evaluate("({currentTime:__qaAudio.currentTime,error:__qaAudio.error?.code??null,paused:__qaAudio.paused})");
    check('actual WAV playback advances current time',playback.currentTime>0.05&&playback.error===null,playback);
    await shift('backward','media-preservation');
    check('overlapping history keeps same playable audio node',await evaluate("document.querySelector('#record-561 audio')===window.__qaAudio&&__qaAudio.currentTime>0.05&&!__qaAudio.error"),true);
    await evaluate('__qaAudio.pause()');
    check('unrecovered image has one short readable placeholder',await evaluate("document.querySelector('#record-562 .media-placeholder').textContent==='图片暂不可用'&&!document.querySelector('#record-562 .bubble')&&!document.querySelector('#record-562 details')"),true);
    const originals = await evaluate("[...document.querySelectorAll('#record-562 .media-original')].map(a=>({href:a.getAttribute('href'),download:a.hasAttribute('download')}))");
    check('reader omits recovery original downloads',originals.length===0,originals);
    const mediaJson=JSON.parse(await fs.readFile(fixture.exports.direct.json,'utf8'));
    check('JSON includes the same media failure reason and aggregate code',mediaJson.messages[562].media_assets[0].error_code==='image_key_unavailable'&&mediaJson.messages[562].media_assets[0].recovery_sources.length===1&&mediaJson.media_issues.some(i=>i.kind==='image'&&i.error_code==='image_key_unavailable'&&i.count===1),mediaJson.media_issues);
    await eventually(()=>evaluate("document.querySelector('#record-563 video')?.readyState>=1"),'MP4 metadata did not load');
    const video=await evaluate("(()=>{const v=document.querySelector('#record-563 video');return {duration:v.duration,width:v.videoWidth,height:v.videoHeight,src:v.getAttribute('src'),error:v.error?.code??null};})()");
    check('local MP4 metadata exposes the two-second multi-frame video',video.duration===2&&video.width===64&&video.height===48&&video.error===null&&video.src==='resources/videos/'+expected.video_sha256+'.mp4',video);
    await evaluate("document.querySelector('#record-563').scrollIntoView({block:'center'})");await frame();
    await evaluate("window.__qaVideo=document.querySelector('#record-563 video');__qaVideo.muted=true;__qaVideo.preload='auto';__qaVideo.loop=true;__qaVideo.play().catch(e=>{window.__qaVideoPlayError=e.name+': '+e.message});void 0");
    let videoPlaybackError;
    try { await eventually(()=>evaluate("__qaVideo.currentTime>0.2&&!__qaVideo.error&&__qaVideo.getVideoPlaybackQuality().totalVideoFrames>1"),'MP4 playback did not advance'); }
    catch(error) { videoPlaybackError=error.message; }
    report.video_playback_probe=await evaluate("({visibility:document.visibilityState,time:__qaVideo.currentTime,paused:__qaVideo.paused,ended:__qaVideo.ended,readyState:__qaVideo.readyState,error:__qaVideo.error?.code??null,playError:window.__qaVideoPlayError??null,frames:__qaVideo.getVideoPlaybackQuality().totalVideoFrames})");
    check('actual local MP4 playback advances current time and multiple frames',!videoPlaybackError&&report.video_playback_probe.time>0.2&&report.video_playback_probe.error===null&&report.video_playback_probe.frames>1,{...report.video_playback_probe,waitError:videoPlaybackError??null});
    await evaluate('__qaVideo.pause()');
    if(videoPlaybackError){
      await evaluate("window.__qaStandaloneVideo=document.createElement('video');__qaStandaloneVideo.src=__qaVideo.src;__qaStandaloneVideo.muted=true;__qaStandaloneVideo.loop=true;__qaStandaloneVideo.preload='auto';__qaStandaloneVideo.style.cssText='position:fixed;left:0;bottom:0;width:64px;height:48px;z-index:99';document.body.append(__qaStandaloneVideo);__qaStandaloneVideo.play().catch(e=>{window.__qaStandaloneVideoError=e.name+': '+e.message});void 0");
      let standaloneError;
      try { await eventually(()=>evaluate('__qaStandaloneVideo.currentTime>0.2&&!__qaStandaloneVideo.error&&__qaStandaloneVideo.getVideoPlaybackQuality().totalVideoFrames>1'),'Standalone fixed MP4 did not advance'); }
      catch(error) { standaloneError=error.message; }
      report.standalone_video_playback_probe=await evaluate("({time:__qaStandaloneVideo.currentTime,paused:__qaStandaloneVideo.paused,readyState:__qaStandaloneVideo.readyState,error:__qaStandaloneVideo.error?.code??null,playError:window.__qaStandaloneVideoError??null,frames:__qaStandaloneVideo.getVideoPlaybackQuality().totalVideoFrames})");
      report.standalone_video_playback_probe.waitError=standaloneError??null;
      report.limitations=[{name:'Fixed synthetic MP4 playback',message:'The fixed multi-frame MP4 decodes metadata; advancing playback remains unverified in this offline headless run.',reader:report.video_playback_probe,standalone:report.standalone_video_playback_probe}];
      await evaluate('__qaStandaloneVideo.pause();__qaStandaloneVideo.remove()');
    }
    check('VoIP protocol becomes a normal readable call bubble',await evaluate("document.querySelector('#record-564 .bubble').textContent==='通话时长 00:08'&&!document.querySelector('#record-564 .media-placeholder')"),true);
    for(const width of [375,1440]){
      await send('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:false});await frame();
      await evaluate("document.querySelector('#record-562').scrollIntoView({block:'center'})");await frame();await shot('chat-simple-call-'+width);
    }
    for(const [width,height] of [[360,320],[320,240],[600,320]]){
      await send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});await frame();
      await evaluate("document.querySelector('#date').value='2026-11-08';document.querySelector('#date').dispatchEvent(new Event('change',{bubbles:true}));document.querySelector('#display-settings').open=true;document.querySelector('#chat-scroll').scrollIntoView({block:'center',behavior:'instant'})");await frame();
      const dimensions=await evaluate("(()=>{const e=document.querySelector('#chat-scroll'),r=e.getBoundingClientRect();return {width:innerWidth,height:innerHeight,readerHeight:e.clientHeight,visible:Math.max(0,Math.min(innerHeight,r.bottom)-Math.max(0,r.top)),stateVisible:!document.querySelector('#search-state').hidden,expanded:document.querySelector('#display-settings').open,dom:document.querySelectorAll('#messages article').length,scrollWidth:document.documentElement.scrollWidth};})()");
      check(`short ${width}x${height} reader remains usable with state and display settings`,dimensions.readerHeight>=220&&dimensions.visible>=Math.min(220,height)&&dimensions.stateVisible&&dimensions.expanded&&dimensions.dom<=300&&dimensions.scrollWidth<=width+1,dimensions);
      if(width===320)await shot('short-320x240');
    }
    await send('Emulation.setDeviceMetricsOverride',{width:1280,height:900,deviceScaleFactor:1,mobile:false});
    await navigate('direct');
    const rangeSourceIndices=Array.from({length:400},(_,index)=>index+200);
    current=await applyRange('2026-11-08','2026-11-09',400);
    check('inclusive two-day range keeps 400 original messages and latest 100 source indexes',current.total===643&&current.filteredTotal===400&&current.start===300&&current.end===400&&current.indices.every((index,position)=>index===500+position),current);
    for(let step=1;step<=3;step++)current=await shift('backward','range-'+step,400,rangeSourceIndices);
    check('range backward eviction reaches first filtered position with original source 200',current.start===0&&current.end===300&&current.indices[0]===200&&current.indices.at(-1)===499&&current.indices.length===300,current);
    current=await shift('forward','range-final',400,rangeSourceIndices);
    check('range forward eviction reaches source 599 with at most 300 DOM rows',current.start===100&&current.end===400&&current.indices[0]===300&&current.indices.at(-1)===599&&current.indices.length===300,current);
    await search('跨页定位哨兵');current=await metrics();
    check('search only finds source 205 inside the applied range',current.hash==='#record-205'&&current.state.includes('1 / 1')&&current.filteredTotal===400&&current.previousHidden&&current.nextHidden,current);
    await search('合成消息 600');current=await metrics();
    check('search excludes matching source text outside the applied range',current.state==='没有匹配的可读内容。'&&current.filteredTotal===400,current);
    await latest();current=await metrics();
    check('latest clears search and date locator while retaining applied range',current.start===300&&current.end===400&&current.filteredTotal===400&&current.dateFrom==='2026-11-08'&&current.dateTo==='2026-11-09'&&current.query===''&&await evaluate("document.querySelector('#date').value===''"),current);
    await evaluate("document.querySelector('#date').value='2026-11-09';document.querySelector('#date').dispatchEvent(new Event('change',{bubbles:true}))");current=await metrics();
    check('date remains a locator inside the applied range with original source ID',current.hash==='#record-400'&&current.filteredTotal===400&&current.state.includes('当前时间范围内')&&current.indices.includes(400),current);
    await evaluate("document.querySelector('#date').value='2026-11-07';document.querySelector('#date').dispatchEvent(new Event('change',{bubbles:true}))");
    check('date locator cannot reveal messages outside the applied range',await evaluate("document.querySelector('#search-state').textContent==='所选日期没有消息。'&&document.querySelector('#messages').dataset.filteredTotal==='400'"),true);
    const appliedBeforeInvalid=await metrics();
    await evaluate("document.querySelector('#date-from').value='2026-11-10';document.querySelector('#date-to').value='2026-11-09';document.querySelector('#range-apply').click()");await frame();current=await metrics();
    check('reversed dates show accessible error and preserve the previous applied view',current.dateFrom===appliedBeforeInvalid.dateFrom&&current.dateTo===appliedBeforeInvalid.dateTo&&current.filteredTotal===400&&JSON.stringify(current.indices)===JSON.stringify(appliedBeforeInvalid.indices)&&await evaluate("document.querySelector('#range-error').textContent.includes('起始日期不能晚于')&&document.querySelector('#date-from').getAttribute('aria-invalid')==='true'&&document.querySelector('#date-to').getAttribute('aria-invalid')==='true'"),current);
    current=await applyRange('2026-11-09','',243);
    check('single-sided lower bound includes its day through latest source',current.start===143&&current.end===243&&current.indices[0]===543&&current.indices.at(-1)===642&&current.dateTo==='',current);
    current=await applyRange('','2026-11-08',400);
    check('single-sided upper bound includes the final second of its day',current.start===300&&current.end===400&&current.indices[0]===300&&current.indices.at(-1)===399&&current.dateFrom==='',current);
    current=await applyRange('1999-01-01','1999-01-01',0);
    check('valid empty range keeps full source count and readable clearable empty state',current.total===643&&current.filteredTotal===0&&current.start===0&&current.end===0&&current.indices.length===0&&await evaluate("document.querySelector('#messages .empty').textContent==='所选时间范围没有消息。'&&!document.querySelector('#range-state').hidden&&document.querySelector('#range-state').textContent.includes('0 条')"),current);
    current=await clearRange();
    check('clearing empty range restores complete latest window and removes invalid state',current.filteredTotal===643&&current.start===543&&current.end===643&&current.indices.length===100&&current.dateFrom===''&&current.dateTo===''&&await evaluate("document.querySelector('#range-state').hidden&&document.querySelector('#range-error').textContent===''&&!document.querySelector('#date-from').hasAttribute('aria-invalid')&&!document.querySelector('#date-to').hasAttribute('aria-invalid')"),current);

    await navigate('features');current=await metrics();
    check('rich cards initialize independently with every original source position',current.total===8&&current.start===0&&current.end===8&&current.indices.join(',')==='0,1,2,3,4,5,6,7',current);
    check('share card preserves literal inert title description and human source',await evaluate("(()=>{const a=document.querySelector('#record-0 .link-card');return a.querySelector('.card-title').textContent==='分享标题<script>字面文本</script>'&&a.querySelector('.card-title').childElementCount===0&&a.querySelector('.card-text').textContent.includes('<img src=')&&a.querySelector('.card-text').childElementCount===0&&a.querySelector('.card-source').textContent==='合成来源'&&!a.querySelector('img,script')&&!document.querySelector('#record-0 .bubble')&&globalThis.__chatQaMalicious===undefined;})()"),true);
    await evaluate("(()=>{const a=document.querySelector('#record-0 .link-card');a.addEventListener('click',event=>{event.preventDefault();window.__qaClickedHref=a.getAttribute('href');},{once:true});a.click();})()");
    check('share card click exposes only the explicit safe HTTPS href without remote navigation',await evaluate(`window.__qaClickedHref===${JSON.stringify(expected.feature_link_href)}&&document.querySelector('#record-0 .link-card').target==='_blank'&&document.querySelector('#record-0 .link-card').rel.includes('noopener')&&document.querySelector('#record-0 .link-card').rel.includes('noreferrer')`),true);
    check('type 33 and 36 mini programs show share titles source and WeChat-only notice',await evaluate("[1,2].every(index=>{const c=document.querySelector('#record-'+index+' .mini_program-card');return c.querySelector('.card-title').textContent==='小程序'+(index===1?'33':'36')+'哨兵'&&c.querySelector('.card-source').textContent==='合成小程序'&&c.querySelector('.card-note').textContent.includes('需在微信中打开')&&!c.hasAttribute('href')&&!c.querySelector('iframe,script');})"),true);
    check('quote reply keeps its own bubble and escaped reference in a blockquote',await evaluate("(()=>{const a=document.querySelector('#record-3'),quote=a.querySelector('.quote-card blockquote');return a.querySelector('.bubble').textContent==='回复正文哨兵'&&quote.querySelector('.card-sender').textContent==='林然'&&quote.querySelector('.card-text').textContent==='引用原文<em>仍是文字</em>'&&quote.querySelector('.card-text').childElementCount===0&&!quote.querySelector('em');})()"),true);
    check('type 6 attachment links the local file and original title',await evaluate(`(()=>{const a=document.querySelector('#record-5 .media-file');return a.textContent==='合成资料.txt'&&a.hasAttribute('download')&&a.getAttribute('href')==='resources/files/${expected.attachment_sha256}.txt'&&!document.querySelector('#record-5 .bubble');})()`),true);
    check('merged forward starts collapsed without duplicated outer attachments',await evaluate("(()=>{const a=document.querySelector('#record-6'),c=a.querySelector('.message-body > .forward-card');return c.querySelector('.card-title').textContent==='双层聊天合集'&&!c.querySelector('.forward-details').open&&!a.querySelector('.message-body > .media-stack')&&!a.querySelector('.message-body > .bubble');})()"),true);
    await evaluate("document.querySelector('#record-6 .forward-details > summary').click();document.querySelector('#record-6 .forward-item .forward-details > summary').click()");await frame();
    check('both disclosure levels expand and preserve sender time and literal text',await evaluate("(()=>{const card=document.querySelector('#record-6 .message-body > .forward-card'),outer=card.querySelector(':scope > details > ol'),nested=outer.children[2].querySelector('.forward-card');return card.querySelector(':scope > details').open&&nested.querySelector(':scope > details').open&&outer.children.length===4&&nested.querySelector('ol').children.length===4&&outer.children[0].textContent.includes('转发甲')&&outer.children[0].textContent.includes('2026-11-09 12:00:00')&&nested.querySelector('li .card-text').textContent==='双层文字哨兵<b>原样保留</b>'&&!nested.querySelector('li .card-text b');})()"),true);
    check('forward association paths attach PNG WAV file MP4 and GIF to correct children',await evaluate(`(()=>{const outer=document.querySelector('#record-6 .message-body > .forward-card > details > ol'),nested=outer.children[2].querySelector('.forward-card > details > ol');return outer.children[1].querySelector('img.media').getAttribute('src')==='resources/images/${expected.png_sha256}.png'&&nested.children[1].querySelector('audio').getAttribute('src')==='resources/voice/${expected.wav_sha256}.wav'&&nested.children[2].querySelector('.media-file').getAttribute('href')==='resources/files/${expected.attachment_sha256}.txt'&&nested.children[2].querySelector('.media-file').textContent==='嵌套资料.txt'&&nested.children[3].querySelector('video').getAttribute('src')==='resources/videos/${expected.video_sha256}.mp4'&&outer.children[3].querySelector('img.media').getAttribute('src')==='resources/stickers/${expected.gif_sha256}.gif'&&!document.querySelector('#record-6 .media-placeholder');})()`),true);
    await evaluate("document.querySelector('#record-4').scrollIntoView({block:'center'})");await frame();
    await eventually(()=>evaluate("document.querySelector('#record-4 img.media')?.complete&&document.querySelector('#record-4 img.media').naturalWidth===96"),'Rich real GIF did not decode');
    const gifClip=await evaluate("(()=>{const image=document.querySelector('#record-4 img.media'),r=image.getBoundingClientRect();return {x:Math.floor(r.left+r.width/2-8),y:Math.floor(r.top+r.height/2-8),width:16,height:16,scale:1};})()");
    const gifSamples=[];
    for(let attempt=0;attempt<12&&new Set(gifSamples.map(sample=>sample.join(','))).size<2;attempt++){
      const capture=await send('Page.captureScreenshot',{format:'png',captureBeyondViewport:false,clip:gifClip});
      const sample=await evaluate(`new Promise((done,fail)=>{const image=new Image();image.onload=()=>{const canvas=document.createElement('canvas');canvas.width=canvas.height=16;const context=canvas.getContext('2d');context.drawImage(image,0,0);done(Array.from(context.getImageData(8,8,1,1).data).slice(0,3));};image.onerror=()=>fail(new Error('GIF screenshot pixel decode failed'));image.src=${JSON.stringify('data:image/png;base64,'+capture.data)};})`);
      gifSamples.push(sample);await sleep(90);
    }
    report.gif_animation_probe={samples:gifSamples,distinct_frames:new Set(gifSamples.map(sample=>sample.join(','))).size};
    check('actual browser GIF paint advances between both distinct animation frames',report.gif_animation_probe.distinct_frames===2&&gifSamples.every(sample=>sample.join(',')==='221,61,69'||sample.join(',')==='35,123,196'),report.gif_animation_probe);
    current=await applyRange('2026-11-08','2026-11-09',5);
    check('rich range includes midnight and final second UTC+08 and excludes time zero',current.indices.join(',')==='1,2,3,5,6'&&current.start===0&&current.end===5&&!current.indices.includes(7),current);
    current=await applyRange('2026-11-09','2026-11-09',3);
    check('UTC day eight message is included in local day nine without reindexing articles',current.indices.join(',')==='2,3,6'&&current.filteredTotal===3,current);
    current=await applyRange('','2026-11-09',6);
    check('rich upper-only range excludes time-zero and next-day GIF',current.indices.join(',')==='0,1,2,3,5,6',current);
    current=await applyRange('2026-11-09','',4);
    check('rich lower-only range includes last-day GIF and excludes time-zero',current.indices.join(',')==='2,3,4,6',current);
    await search('未知时间0哨兵');
    check('unknown-time text is excluded from applied-range search',await evaluate("document.querySelector('#search-state').textContent==='没有匹配的可读内容。'"),true);
    current=await clearRange();await search('未知时间0哨兵');
    check('range clear restores time-zero text and unknown date display',current.filteredTotal===8&&current.indices.includes(7)&&await evaluate("location.hash==='#record-7'&&document.querySelector('#record-7 .bubble').textContent==='未知时间0哨兵'&&!document.querySelector('#record-7 time')&&[...document.querySelectorAll('#messages .date')].some(e=>e.textContent==='未知时间')"),current);
    await latest();
    for(const width of widths){
      await send('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
      await evaluate("document.querySelector('#range-settings').open=true;document.querySelector('#date-from').value='2026-11-08';document.querySelector('#date-to').value='2026-11-09';document.querySelectorAll('#record-6 .forward-details').forEach(e=>e.open=true);document.querySelector('#chat-scroll').scrollTop=0");await frame();
      const layout=await metrics();report.viewports.push({...layout,fixture:'features',range_expanded:true});
      check(`rich cards and expanded filter ${width} have no horizontal overflow`,layout.scrollWidth<=width+1&&layout.overflow.length===0,layout);
      const targets=await evaluate("[...document.querySelectorAll('#range-settings > summary,.range-controls input,.range-controls button,.forward-details > summary,.media-file')].filter(e=>e.getClientRects().length).map(e=>({name:e.id||e.className||e.tagName,width:e.getBoundingClientRect().width,height:e.getBoundingClientRect().height,whiteSpace:getComputedStyle(e).whiteSpace,scrollWidth:e.scrollWidth,clientWidth:e.clientWidth}))");
      check(`expanded filter and disclosure ${width} controls have 44px targets and unbroken labels`,targets.length>=8&&targets.every(target=>target.width>=44&&target.height>=44&&target.scrollWidth<=target.clientWidth+1)&&targets.filter(target=>target.name==='range-apply'||target.name==='range-clear'||target.name==='SUMMARY').every(target=>target.whiteSpace==='nowrap'),targets);
      const contrast=await evaluate("(()=>{const rgb=value=>{const numbers=value.match(/[0-9.]+/g)||[];return numbers.length>=3?numbers.slice(0,3).map(Number):[255,255,255];},luminance=color=>rgb(color).map(c=>{c/=255;return c<=0.04045?c/12.92:((c+0.055)/1.055)**2.4;}).reduce((sum,c,index)=>sum+c*[0.2126,0.7152,0.0722][index],0),background=e=>{for(let p=e;p;p=p.parentElement){const color=getComputedStyle(p).backgroundColor;if(color!=='transparent'&&color!=='rgba(0, 0, 0, 0)')return color;}return 'rgb(255, 255, 255)';};return [...document.querySelectorAll('.card-title,.card-text,.card-source,.card-note,.card-sender,.range-controls label,.range-controls button,#range-state,#range-settings > summary,.forward-details > summary')].filter(e=>e.getClientRects().length&&e.textContent.trim()).map(e=>{const style=getComputedStyle(e),fg=luminance(style.color),bg=luminance(background(e));return {name:e.className||e.id||e.tagName,ratio:(Math.max(fg,bg)+0.05)/(Math.min(fg,bg)+0.05)};});})()");
      check(`rich card and filter ${width} readable text meets 4.5 contrast`,contrast.length>=10&&contrast.every(item=>item.ratio>=4.5),contrast);
      await shot('chat-features-filter-'+width);
      await evaluate("document.querySelector('#record-6').scrollIntoView({block:'start'})");await frame();await shot('chat-features-forward-'+width);
    }
    await send('Emulation.setDeviceMetricsOverride',{width:1280,height:800,deviceScaleFactor:1,mobile:false});await navigate('group');current=await metrics();
    check('group starts latest 100 of 243 in all-left mode',current.start===143&&current.end===243&&current.indices.length===100&&current.outgoing===0,current);
    check('group never presents who-is-me controls',await evaluate("!document.querySelector('#self-picker')&&!document.querySelector('#self-select')&&!document.querySelector('#reset-self')"),true);
    await shift('backward','group-1',243);current=await shift('backward','group-2',243);
    check('group real wheel reaches complete 243-record window',current.start===0&&current.end===243&&current.indices.length===243&&current.outgoing===0,current);
    await navigate('showcase');
    const showcaseHTML=await fs.readFile(fixture.exports.showcase.page,'utf8');
    check('short showcase exports only the HTML reading product',fixture.exports.showcase.json===''&&!(await fs.readdir(fixture.exports.showcase.product)).includes('messages.json')&&!showcaseHTML.includes('qa-showcase-private-source'),fixture.exports.showcase);
    check('short showcase shows complete text image call and confirmed left-right chat',await evaluate("document.querySelectorAll('#messages article').length===7&&document.querySelectorAll('#messages .outgoing').length===3&&document.querySelector('#record-5 .bubble').textContent==='通话时长 00:08'&&!document.querySelector('#record-3 .bubble')&&!document.querySelector('#messages details')&&!document.querySelector('.profile-details')&&!document.querySelector('pre')"),true);
    await eventually(()=>evaluate("document.querySelector('#record-3 img.media').complete&&document.querySelector('#record-3 img.media').naturalWidth===160"),'Showcase actual PNG did not decode');
    for(const width of [375,1440]){
      await send('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});await frame();
      await evaluate("document.querySelector('#chat-scroll').scrollTop=0");await frame();
      const layout=await metrics();
      check(`showcase ${width} has no horizontal overflow`,layout.scrollWidth<=width+1&&layout.overflow.length===0,layout.overflow);
      await shot('chat-showcase-'+width);
    }
    await send('Emulation.setScriptExecutionDisabled',{value:true});
    for(const kind of ['direct','group','unknown','conflicting']){
      const count=kind==='group'?243:643;
      await send('Page.navigate',{url:pathToFileURL(fixture.exports[kind].page).href});
      await eventually(()=>evaluate(`document.querySelectorAll('noscript article.message').length===${count}`),'No-JS '+kind+' did not load full records');
      check(`no-JS ${kind} contains every original record in order`,await evaluate(`(()=>{const a=[...document.querySelectorAll('noscript article.message')];return a.length===${count}&&a.every((e,i)=>Number(e.dataset.recordIndex)===i);})()`),count);
      check(`no-JS ${kind} keeps complete long message text without raw data`,await evaluate(`(()=>{const a=document.querySelector('noscript [data-record-index="123"]');return a.querySelector('.bubble').textContent===${JSON.stringify(expected.long_text)}&&!a.querySelector('pre')&&!a.querySelector('details');})()`),true);
      check(`no-JS ${kind} keeps local avatars without profile panels`,await evaluate("!document.querySelector('.profile-details')&&[...document.querySelectorAll('noscript img.avatar')].every(i=>/^resources\\/avatars\\/[a-f0-9]{64}\\.png$/.test(i.getAttribute('src')))"),true);
      const outgoingCount=kind==='direct'?321:0;
      check(`no-JS ${kind} direction matches confirmed identity evidence`,await evaluate(`document.querySelectorAll('noscript article.outgoing').length===${outgoingCount}`),outgoingCount);
      if(kind==='direct'){
        check('no-JS renders literal user text in source order without technical disclosures',await evaluate(`(()=>{const raw=${JSON.stringify(expected.direct_raw)},skip=new Set([17,560,561,562,563,564]);return [...document.querySelectorAll('noscript article.message')].every((e,i)=>skip.has(i)||e.querySelector('.bubble').textContent===raw[i]);})()`),643);
        check('no-JS renders source 17 as an escaped safe link card',await evaluate("(()=>{const article=document.querySelector('noscript [data-record-index=\"17\"]'),card=article.querySelector('.link-card');return !article.querySelector('.bubble')&&card.querySelector('.card-title').textContent==='链接正文哨兵'&&card.querySelector('.card-text').textContent==='可读说明'&&card.getAttribute('href')==='https://example.invalid/read'&&card.rel.includes('noopener')&&card.rel.includes('noreferrer');})()"),true);
        check('no-JS includes PNG and playable WAV without duplicate media text',await evaluate(`!!document.querySelector('noscript [data-record-index="560"] img.media')&&!document.querySelector('noscript [data-record-index="560"] .bubble')&&document.querySelector('noscript [data-record-index="561"] audio').getAttribute('src')===${JSON.stringify(voice.src)}`),true);
        check('no-JS keeps concise unavailable media playable MP4 and readable VoIP',await evaluate(`document.querySelector('noscript [data-record-index="562"] .media-placeholder').textContent==='图片暂不可用'&&!document.querySelector('noscript .media-original')&&document.querySelector('noscript [data-record-index="563"] video').getAttribute('src')===${JSON.stringify(video.src)}&&document.querySelector('noscript [data-record-index="564"] .bubble').textContent==='通话时长 00:08'`),true);
        await evaluate("document.querySelector('noscript [data-record-index="+'"123"'+"]').scrollIntoView({block:'center'})");await shot('full-records-nojs');
      }
    }
    await send('Page.navigate',{url:pathToFileURL(fixture.exports.features.page).href});
    await eventually(()=>evaluate("document.querySelectorAll('noscript article.message').length===8"),'No-JS rich-feature source did not load every record');
    check('no-JS rich cards retain all original positions without private XML or diagnostics',await evaluate("[...document.querySelectorAll('noscript article.message')].every((e,index)=>Number(e.dataset.recordIndex)===index)&&!document.querySelector('noscript pre')&&!document.querySelector('.profile-details')&&!document.querySelector('noscript .media-original')&&globalThis.__chatQaMalicious===undefined"),8);
    check('no-JS renders both small programs and separate reply quote card',await evaluate("document.querySelectorAll('noscript .mini_program-card').length===2&&document.querySelector('noscript [data-record-index=\"3\"] .bubble').textContent==='回复正文哨兵'&&document.querySelector('noscript [data-record-index=\"3\"] blockquote .card-text').textContent==='引用原文<em>仍是文字</em>'&&!document.querySelector('noscript [data-record-index=\"3\"] blockquote em')"),true);
    await evaluate("document.querySelector('noscript [data-record-index=\"6\"] .forward-details > summary').click();document.querySelector('noscript [data-record-index=\"6\"] .forward-item .forward-details > summary').click()");
    check('no-JS native disclosures expand both forward levels and attach exact local child media',await evaluate(`(()=>{const article=document.querySelector('noscript [data-record-index="6"]'),card=article.querySelector('.message-body > .forward-card'),outer=card.querySelector(':scope > details > ol'),nested=outer.children[2].querySelector('.forward-card > details > ol');return card.querySelector(':scope > details').open&&outer.children[2].querySelector('details').open&&outer.children.length===4&&nested.children.length===4&&outer.children[1].querySelector('img').getAttribute('src')==='resources/images/${expected.png_sha256}.png'&&nested.children[1].querySelector('audio').getAttribute('src')==='resources/voice/${expected.wav_sha256}.wav'&&nested.children[2].querySelector('.media-file').getAttribute('href')==='resources/files/${expected.attachment_sha256}.txt'&&nested.children[3].querySelector('video').getAttribute('src')==='resources/videos/${expected.video_sha256}.mp4'&&outer.children[3].querySelector('img').getAttribute('src')==='resources/stickers/${expected.gif_sha256}.gif'&&!article.querySelector('.message-body > .media-stack')&&!article.querySelector('.media-placeholder');})()`),true);
    check('no-JS retains real GIF local file and labels unknown time-zero without a fabricated date',await evaluate(`document.querySelector('noscript [data-record-index="4"] img.media').getAttribute('src')==='resources/stickers/${expected.gif_sha256}.gif'&&document.querySelector('noscript [data-record-index="5"] .media-file').hasAttribute('download')&&document.querySelector('noscript [data-record-index="7"] .bubble').textContent==='未知时间0哨兵'&&document.querySelector('noscript [data-record-index="7"] time').textContent==='未知时间'&&document.querySelector('noscript [data-record-index="7"] time').title==='未知时间'&&!document.querySelector('noscript [data-record-index="7"] time').hasAttribute('datetime')`),true);
    await evaluate("document.querySelector('noscript [data-record-index=\"6\"]').scrollIntoView({block:'start'})");await shot('chat-features-forward-nojs');
    check('no JavaScript or browser console errors',report.javascript_errors.length===0,report.javascript_errors);
    check('zero remote requests while offline',report.remote_requests.length===0,report.remote_requests);
    check('all production sources retain frozen byte hashes',(await Promise.all(Object.entries(fixture.source_sha256).map(async([name,digest])=>hash(await fs.readFile(join(repo,name)))===digest))).every(Boolean),fixture.source_sha256);

  } catch (error) {
    report.fatal_error = error.stack || String(error);
  } finally {
    if (cdp) {
      try { await cdp.send('Browser.close'); } catch { /* Browser can close its socket before replying. */ }
      cdp.close();
    }
    if (chrome && exitPromise) {
      let result = await Promise.race([exitPromise, sleep(5000).then(() => null)]);
      if (!result && chrome.exitCode === null) {
        chrome.kill();
        result = await Promise.race([exitPromise, sleep(5000).then(() => null)]);
      }
      report.browser_exit = result;
    }
    if (profile) {
      try {
        const realProfile = await fs.realpath(profile);
        const owner = JSON.parse(await fs.readFile(join(realProfile, '.chat-qa-owner.json'), 'utf8'));
        if (!samePath(profile, realProfile) || !samePath(dirname(realProfile), runRoot)
          || !basename(realProfile).startsWith('chrome-profile-') || owner.token !== profileToken || !samePath(owner.profile, realProfile)) {
          throw new Error('Profile ownership/path validation failed; retained');
        }
        if (chrome && !report.browser_exit) throw new Error('Owned Chrome did not exit; retained profile');
        await fs.rm(realProfile, { recursive: true, force: false, maxRetries: 10, retryDelay: 100 });
        report.profile_cleanup = { verified_owned_path: realProfile, removed: true };
      } catch (error) { report.profile_cleanup = { path: profile, removed: false, error: error.message }; }
    }
    report.finished_at = new Date().toISOString();
    report.ok = !report.fatal_error && report.checks.length > 0 && report.checks.every(item => item.pass) && report.profile_cleanup?.removed === true;
    await fs.writeFile(reportPath, JSON.stringify(report, null, 2) + '\n');
    console.log(JSON.stringify({ ok: report.ok, report: reportPath, checks: report.checks.length,
      failures: report.checks.filter(item => !item.pass).map(item => item.name), fatal_error: report.fatal_error,
      screenshots: report.screenshots, profile_cleanup: report.profile_cleanup }, null, 2));
  }
  return report.ok;
}

try { process.exitCode = await run(optionsFor(process.argv.slice(2))) ? 0 : 1; }
catch (error) { console.error(error.stack || String(error)); process.exitCode = 1; }
