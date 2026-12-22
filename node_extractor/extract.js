'use strict';

/**
 * Unified Douyin video metadata & CDN media extractor powered by Playwright.
 *
 * Captures both:
 *   1. `/aweme/v1/web/aweme/detail` JSON API (clean author/desc/publish time + muxed play_addr URLs)
 *   2. Real `douyinvod.com` / bytecdn media responses (explicitly filtering out `uuu_265.mp4` codec probes)
 *
 * Usage:
 *   node node_extractor/extract.js --url <douyin_url> [--video-id <id>] [--out <file.json>]
 *     [--cookies <cookies.txt>] [--chrome <exe>] [--timeout 60000] [--wait 18000] [--probe-only]
 */

const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');
const {
  parseCliArgs,
  findChromiumExecutable,
  parseNetscapeCookies,
  writeNetscapeCookies,
  extractVideoIdFromUrl,
  detectPageAuthState,
} = require('./common');

function log(msg) {
  process.stderr.write(`${msg}\n`);
}

function isDummyProbeUrl(url) {
  const u = (url || '').toLowerCase();
  return !u || u.includes('uuu_265') || u.includes('douyinstatic.com/obj/douyin-pc-web/');
}

function isMediaUrl(url, contentType) {
  if (isDummyProbeUrl(url)) return false;
  const ct = (contentType || '').toLowerCase();
  if (ct.startsWith('video/') || ct.startsWith('audio/')) return true;
  if (!/(douyinvod\.com|365yg\.com|amemv\.com|bytecdn|ixigua|zjcdn|snssdk)/i.test(url)) {
    return false;
  }
  return /(\.mp4|\/play\/|video\/tos|mime_type=video|mime_type=audio)/i.test(url);
}

function formatEpoch(sec) {
  const num = Number(sec);
  if (!Number.isFinite(num) || num <= 0) return '';
  const d = new Date(num * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function parseAwemeDetail(jsonPayload) {
  const detail = jsonPayload && jsonPayload.aweme_detail;
  if (!detail || typeof detail !== 'object') return null;

  const videoId = String(detail.aweme_id || '');
  const desc = String(detail.desc || '').trim();
  const author = String((detail.author && detail.author.nickname) || '').trim();
  const published = formatEpoch(detail.create_time);

  const playUrls = [];
  const addList = (list) => {
    if (!Array.isArray(list)) return;
    for (const u of list) {
      if (typeof u === 'string' && u.startsWith('http') && !isDummyProbeUrl(u) && !playUrls.includes(u)) {
        playUrls.push(u);
      }
    }
  };

  if (detail.video) {
    // Prefer standard play_addr (usually muxed MP4 with both video & audio)
    if (detail.video.play_addr) {
      addList(detail.video.play_addr.url_list);
    }
    if (detail.video.play_addr_h264) {
      addList(detail.video.play_addr_h264.url_list);
    }
    if (Array.isArray(detail.video.bit_rate)) {
      for (const br of detail.video.bit_rate) {
        if (br && br.play_addr) {
          addList(br.play_addr.url_list);
        }
      }
    }
  }
  // Fallback: standalone audio track if available
  if (detail.music && detail.music.play_url) {
    addList(detail.music.play_url.url_list);
  }

  return {
    video_id: videoId,
    title: desc,
    desc,
    author,
    published,
    play_urls: playUrls,
  };
}

async function readDomSnapshot(page) {
  return page.evaluate(() => {
    const videos = Array.from(document.querySelectorAll('video')).filter((v) => {
      const s = (v.currentSrc || v.src || '').toLowerCase();
      return Boolean(s) && !s.includes('uuu_265') && !s.includes('douyinstatic.com');
    });
    const realVideo = videos[0] || null;
    const descEl =
      document.querySelector('[data-e2e="video-desc"]') ||
      document.querySelector('[data-e2e="detail-video-info"]');
    const userEl =
      document.querySelector('[data-e2e="user-info"]') ||
      document.querySelector('[data-e2e="feed-video-nickname"]') ||
      document.querySelector('a[href*="/user/"]');
    const pubEl = document.querySelector('[data-e2e="detail-video-publish-time"]');

    const rawTitle = (document.title || '').replace(/\s*-\s*抖音\s*$/, '').trim();
    const rawAuthor = userEl ? (userEl.innerText || '').trim().split('\n')[0].trim() : '';
    const rawDesc = descEl ? (descEl.innerText || '').trim() : '';
    const rawPub = pubEl ? (pubEl.innerText || '').replace(/^发布时间[：:]\s*/, '').trim() : '';

    let published = rawPub;
    if (!published) {
      const bodyText = (document.body ? document.body.innerText : '').slice(0, 3000);
      const m = bodyText.match(/发布时间[：:]\s*(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)/);
      if (m) published = m[1];
    }

    const bodySnippet = (document.body ? document.body.innerText : '').slice(0, 1500);

    return {
      title: rawTitle,
      desc: rawDesc,
      author: rawAuthor.replace(/^@/, ''),
      published,
      videoSrc: realVideo ? realVideo.currentSrc || realVideo.src || '' : '',
      hasVideo: Boolean(realVideo),
      videoCount: videos.length,
      bodySnippet,
    };
  });
}

async function main() {
  const args = parseCliArgs(process.argv.slice(2));
  const targetUrl = args.url;
  if (!targetUrl) {
    log('[error] Missing required --url argument');
    process.exit(2);
  }

  const timeoutMs = parseInt(args.timeout, 10) || 60000;
  const maxWaitMs = Math.max(parseInt(args.wait, 10) || 18000, 12000);
  const authWaitMs = Math.max(parseInt(args['auth-wait'], 10) || 120000, 30000);
  const headed = Boolean(args.headed);
  const probeOnly = Boolean(args['probe-only']);
  const cookiesPath = args.cookies || '';
  const profileDir = args['profile-dir'] || '';
  const chromeExe = findChromiumExecutable(args.chrome || '', chromium);

  const commonContextOpts = {
    userAgent:
      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    viewport: headed ? { width: 1100, height: 760 } : { width: 1280, height: 800 },
    locale: 'zh-CN',
  };

  let browser = null;
  let context = null;
  if (profileDir) {
    fs.mkdirSync(profileDir, { recursive: true });
    const persistentOpts = {
      headless: !headed,
      ...commonContextOpts,
    };
    if (headed) persistentOpts.args = ['--window-size=1100,760'];
    if (chromeExe) persistentOpts.executablePath = chromeExe;
    context = await chromium.launchPersistentContext(profileDir, persistentOpts);
  } else {
    const launchOptions = { headless: !headed };
    if (headed) launchOptions.args = ['--window-size=1100,760'];
    if (chromeExe) launchOptions.executablePath = chromeExe;
    browser = await chromium.launch(launchOptions);
    context = await browser.newContext(commonContextOpts);
  }

  try {
    if (cookiesPath) {
      try {
        const existingProfileCookies = await context.cookies('https://www.douyin.com');
        if (existingProfileCookies.length === 0) {
          const parsed = parseNetscapeCookies(cookiesPath);
          if (parsed.length > 0) {
            await context.addCookies(parsed);
            log(`[cookies] seeded ${parsed.length} cookies from ${cookiesPath}`);
          }
        }
      } catch (err) {
        log(`[warn] failed to load cookies: ${err.message}`);
      }
    }

    const page = context.pages()[0] || (await context.newPage());
    const cdnUrlSet = new Set();
    let apiDetail = null;

    page.on('response', async (resp) => {
      try {
        const respUrl = resp.url();
        const status = resp.status();
        const contentType = resp.headers()['content-type'] || '';

        if (status === 200 && respUrl.includes('/aweme/v1/web/aweme/detail')) {
          try {
            const payload = await resp.json();
            const parsed = parseAwemeDetail(payload);
            if (parsed && (parsed.play_urls.length > 0 || parsed.desc)) {
              apiDetail = parsed;
              log(`[api] captured aweme/detail: author=${parsed.author}, play_urls=${parsed.play_urls.length}`);
            }
          } catch (_) {
            // Ignore non-JSON body
          }
          return;
        }

        if (status >= 200 && status < 400 && isMediaUrl(respUrl, contentType)) {
          if (!cdnUrlSet.has(respUrl)) {
            cdnUrlSet.add(respUrl);
            log(`[cdn] ${respUrl.slice(0, 120)}`);
          }
        }
      } catch (_) {
        // Ignore transient response errors.
      }
    });

    log(`[load] opening ${targetUrl}`);
    await page
      .goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: timeoutMs })
      .catch((err) => log(`[warn] goto: ${err.message}`));

    // Poll dynamically until aweme/detail + media URLs are ready, or timeout expires.
    // In headed mode, if Douyin displays a verification gate, stay open and let the user
    // complete it manually in-place, then continue automatically once the video loads.
    let waitLimit = probeOnly ? 5000 : maxWaitMs;
    const startedAt = Date.now();
    let scrolled = false;
    let notifiedAuthWait = false;
    while (Date.now() - startedAt < waitLimit) {
      await page.waitForTimeout(1000);
      const elapsed = Date.now() - startedAt;

      if (apiDetail && apiDetail.play_urls.length > 0) {
        await page.waitForTimeout(1000);
        break;
      }

      const curTitle = (await page.title().catch(() => '')) || '';
      const onVerifyPage = /验证码|安全验证|captcha/i.test(curTitle);
      if (onVerifyPage) {
        if (!headed || probeOnly) {
          break;
        }
        if (!notifiedAuthWait) {
          notifiedAuthWait = true;
          waitLimit = Math.max(waitLimit, elapsed + authWaitMs);
          log('[action] 抖音弹出安全验证，请在可见浏览器窗口中手动完成，完成后将自动继续...');
        }
        continue;
      }

      if (!probeOnly && !scrolled && elapsed >= 6000 && cdnUrlSet.size === 0) {
        scrolled = true;
        log('[retry] scrolling once to trigger player hydration...');
        await page.mouse.wheel(0, 500).catch(() => {});
      }
    }

    // In headed mode, persist updated cookies back to cookies.txt when extraction succeeds
    if (headed && cookiesPath && (apiDetail || cdnUrlSet.size > 0)) {
      try {
        const latestCookies = await context.cookies();
        writeNetscapeCookies(cookiesPath, latestCookies, 'Synced by douyin-extract (headed extract)');
      } catch (err) {
        log(`[warn] failed to sync cookies: ${err.message}`);
      }
    }

    const snapshot = await readDomSnapshot(page);
    const resolvedUrl = page.url() || targetUrl;
    const resolvedVideoId =
      (apiDetail && apiDetail.video_id) ||
      args['video-id'] ||
      extractVideoIdFromUrl(resolvedUrl) ||
      extractVideoIdFromUrl(targetUrl);

    // Combine muxed play_addr URLs from aweme/detail FIRST, then intercepted CDN URLs
    const combinedUrls = [];
    const seenUrls = new Set();
    const pushUrl = (u) => {
      if (u && !isDummyProbeUrl(u) && !u.startsWith('blob:') && !seenUrls.has(u)) {
        seenUrls.add(u);
        combinedUrls.push(u);
      }
    };
    if (apiDetail) {
      for (const u of apiDetail.play_urls) pushUrl(u);
    }
    for (const u of cdnUrlSet) pushUrl(u);

    const authCheck = detectPageAuthState({
      title: snapshot.title,
      bodySnippet: snapshot.bodySnippet,
      resolvedUrl,
      hasVideo: snapshot.hasVideo || combinedUrls.length > 0,
      cdnUrls: combinedUrls,
    });

    const result = {
      original_url: targetUrl,
      resolved_url: resolvedUrl,
      video_id: resolvedVideoId,
      title: (apiDetail && apiDetail.title) || snapshot.title,
      desc: (apiDetail && apiDetail.desc) || snapshot.desc,
      author: (apiDetail && apiDetail.author) || snapshot.author,
      published: (apiDetail && apiDetail.published) || snapshot.published,
      video_src: isDummyProbeUrl(snapshot.videoSrc) ? '' : snapshot.videoSrc,
      cdn_urls: combinedUrls,
      auth_state: authCheck.status,
      auth_reason: authCheck.reason,
      extracted_at: new Date().toISOString(),
    };

    if (args.out) {
      const outFile = path.resolve(args.out);
      fs.mkdirSync(path.dirname(outFile), { recursive: true });
      fs.writeFileSync(outFile, JSON.stringify(result, null, 2), 'utf-8');
      log(`[done] saved metadata to ${outFile}`);
    }

    process.stdout.write(JSON.stringify(result, null, 2) + '\n');

    if (authCheck.status === 'verification_required' || authCheck.status === 'login_required') {
      process.exitCode = 3;
    }
  } finally {
    if (browser) {
      await browser.close();
    } else if (context) {
      await context.close();
    }
  }
}

main().catch((err) => {
  log(`[error] ${err && err.stack ? err.stack : err}`);
  process.exit(1);
});
