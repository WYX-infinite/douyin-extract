'use strict';

/**
 * Unified Douyin video metadata & CDN media extractor powered by Playwright.
 *
 * Usage:
 *   node node_extractor/extract.js --url <douyin_url> [--video-id <id>] [--out <file.json>]
 *     [--cookies <cookies.txt>] [--chrome <exe>] [--timeout 60000] [--wait 8000] [--probe-only]
 */

const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');
const {
  parseCliArgs,
  findChromiumExecutable,
  parseNetscapeCookies,
  extractVideoIdFromUrl,
  detectPageAuthState,
} = require('./common');

function log(msg) {
  process.stderr.write(`${msg}\n`);
}

function isMediaUrl(url, contentType) {
  const ct = (contentType || '').toLowerCase();
  if (ct.startsWith('video/')) return true;
  if (!/(douyinvod\.com|365yg\.com|amemv\.com|bytecdn|ixigua|zjcdn|snssdk)/i.test(url)) {
    return false;
  }
  return /(\.mp4|\/play\/|video\/tos|mime_type=video)/i.test(url);
}

async function readDomSnapshot(page) {
  return page.evaluate(() => {
    const video = document.querySelector('video');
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
      videoSrc: video ? video.currentSrc || video.src || '' : '',
      hasVideo: Boolean(video && (video.currentSrc || video.src)),
      videoCount: document.querySelectorAll('video').length,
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
  const renderWaitMs = parseInt(args.wait, 10) || 8000;
  const probeOnly = Boolean(args['probe-only']);
  const cookiesPath = args.cookies || '';
  const chromeExe = findChromiumExecutable(args.chrome || '', chromium);

  const launchOptions = {
    headless: !args.headed,
    args: ['--disable-blink-features=AutomationControlled'],
  };
  if (chromeExe) {
    launchOptions.executablePath = chromeExe;
  }

  const browser = await chromium.launch(launchOptions);
  try {
    const context = await browser.newContext({
      userAgent:
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
      viewport: { width: 1280, height: 800 },
      locale: 'zh-CN',
    });

    if (cookiesPath) {
      try {
        const parsed = parseNetscapeCookies(cookiesPath);
        if (parsed.length > 0) {
          await context.addCookies(parsed);
          log(`[cookies] loaded ${parsed.length} cookies from ${cookiesPath}`);
        }
      } catch (err) {
        log(`[warn] failed to load cookies: ${err.message}`);
      }
    }

    const page = await context.newPage();
    const cdnUrlSet = new Set();
    page.on('response', (resp) => {
      try {
        const respUrl = resp.url();
        const status = resp.status();
        const contentType = resp.headers()['content-type'] || '';
        if (status >= 200 && status < 400 && isMediaUrl(respUrl, contentType)) {
          if (!cdnUrlSet.has(respUrl)) {
            cdnUrlSet.add(respUrl);
            log(`[cdn] ${respUrl.slice(0, 120)}`);
          }
        }
      } catch (_) {
        // Ignore transient response header read errors.
      }
    });

    log(`[load] opening ${targetUrl}`);
    await page
      .goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: timeoutMs })
      .catch((err) => log(`[warn] goto: ${err.message}`));

    await page.waitForTimeout(probeOnly ? Math.min(renderWaitMs, 5000) : renderWaitMs);

    let snapshot = await readDomSnapshot(page);
    if (!probeOnly && !snapshot.hasVideo && cdnUrlSet.size === 0) {
      log('[retry] no video yet, scrolling once...');
      await page.mouse.wheel(0, 600);
      await page.waitForTimeout(3500);
      snapshot = await readDomSnapshot(page);
    }

    const resolvedUrl = page.url() || targetUrl;
    const resolvedVideoId =
      args['video-id'] || extractVideoIdFromUrl(resolvedUrl) || extractVideoIdFromUrl(targetUrl);
    const cdnUrls = Array.from(cdnUrlSet);

    const authCheck = detectPageAuthState({
      title: snapshot.title,
      bodySnippet: snapshot.bodySnippet,
      resolvedUrl,
      hasVideo: snapshot.hasVideo,
      cdnUrls,
    });

    const result = {
      original_url: targetUrl,
      resolved_url: resolvedUrl,
      video_id: resolvedVideoId,
      title: snapshot.title,
      desc: snapshot.desc,
      author: snapshot.author,
      published: snapshot.published,
      video_src: snapshot.videoSrc,
      cdn_urls: cdnUrls,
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
    await browser.close();
  }
}

main().catch((err) => {
  log(`[error] ${err && err.stack ? err.stack : err}`);
  process.exit(1);
});
