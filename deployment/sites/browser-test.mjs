/** Chromium regression through a loopback proxy that rewrites Host like Cloud Preview. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer as createProxy, request as forward } from "node:http";
import { createRequire } from "node:module";
import { createServer } from "node:net";
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const here = fileURLToPath(new URL(".", import.meta.url));
const testRoot = await mkdtemp(join(process.env.EQUITY_TEST_TEMP ?? here, ".browser-test-"));
const output = process.env.EQUITY_HOSTED_SCREENSHOTS;
const getPort = () => new Promise((done, fail) => {
  const handle = createServer().once("error", fail).listen(0, "127.0.0.1", () => {
    const port = handle.address().port;
    handle.close(() => done(port));
  });
});
const port = await getPort(), apiPort = await getPort();
const proxy = createProxy((incoming, outgoing) => {
  const upstream = forward({
    hostname: "127.0.0.1", port, path: incoming.url, method: incoming.method,
    headers: {...incoming.headers, host: "127.0.0.1:" + port},
  }, response => {
    outgoing.writeHead(response.statusCode, response.headers);
    response.pipe(outgoing);
  });
  upstream.on("error", () => { outgoing.writeHead(502).end(); });
  incoming.pipe(upstream);
});
await new Promise((done, fail) => proxy.once("error", fail).listen(0, "127.0.0.1", done));
const origin = "http://127.0.0.1:" + proxy.address().port;
const previewEnv = {...process.env};
delete previewEnv.CODEX_PREVIEW_HOST;
const server = spawn(process.execPath, ["dev.mjs", "--port", String(port), "--origin", origin], {
  cwd: here, stdio: ["ignore", "pipe", "pipe"],
  env: {...previewEnv, EQUITY_SYNTHETIC_DATABASE: `sqlite+pysqlite:///${join(testRoot, "equity.sqlite")}`,
        EQUITY_SYNTHETIC_API_PORT: String(apiPort), EQUITY_SYNTHETIC_HOST: "127.0.0.1"},
});
let logs = "";
for (const stream of [server.stdout, server.stderr]) stream.on("data", chunk => {logs = (logs + chunk).slice(-5000);});
let browser;
try {
  for (let n = 0; ; n++) {
    if (server.exitCode !== null || n > 60) throw new Error("Synthetic fixture did not start\n" + logs);
    try {
      const ready = await fetch(`http://127.0.0.1:${apiPort}/health`);
      if (ready.ok && (await fetch(origin + "/")).ok) break;
    } catch { /* waiting for the harness and API */ }
    await new Promise(done => setTimeout(done, 150));
  }
  browser = await chromium.launch({executablePath: process.env.EQUITY_CHROMIUM || undefined,
                                  args: ["--no-sandbox"], headless: true});
  const allTraffic = [], errors = [];
  const context = async () => {
    const ctx = await browser.newContext({viewport: {width: 1440, height: 1000}});
    const page = await ctx.newPage();
    page.setDefaultTimeout(12_000);
    page.on("request", req => allTraffic.push({url: req.url(), data: req.postData() ?? ""}));
    page.on("pageerror", err => errors.push(String(err)));
    return page;
  };
  const signin = async (page, account, code) => {
    await page.goto(origin + "/_synthetic/sign-in?account=" + account);
    if (code) {
      await page.getByLabel("일회용 초대 코드").fill(code);
      await page.getByLabel(/동의합니다/).check();
      await page.getByRole("button", {name: "초대 수락"}).click();
    } else if (account === "owner") {
      await page.getByLabel(/동의합니다/).check();
      await page.getByRole("button", {name: "내 공간 열기"}).click();
    }
  };
  const admin = await context();
  await admin.goto(origin);
  await admin.getByRole("link", {name: "owner", exact: true}).click();
  const rejected = await admin.request.post(origin + "/api/hosted/session", {data: {},
    headers: {Origin: "https://other.example.test"}});
  assert.equal(rejected.status(), 403);
  assert.equal((await rejected.json()).error, "origin_denied");
  const pendingLogin = admin.waitForResponse(response =>
    response.url() === origin + "/api/hosted/session" && response.request().method() === "POST");
  await admin.getByLabel(/동의합니다/).check();
  await admin.getByRole("button", {name: "내 공간 열기"}).click();
  assert.equal((await pendingLogin).status(), 204);
  await admin.getByRole("button", {name: "서비스 관리"}).click();
  const invite = async name => {
    await admin.getByLabel("초대 이메일").fill(name + "@example.test");
    await admin.getByRole("button", {name: "일회용 코드 만들기"}).click();
    const input = admin.getByLabel("초대 코드", {exact: true});
    await input.waitFor();
    const code = await input.inputValue();
    await admin.getByRole("button", {name: "코드 닫기"}).click();
    return code;
  };
  const aCode = await invite("alice"), bCode = await invite("bob");
  await admin.getByRole("button", {name: "모의 AI 시작"}).click();
  await admin.getByText("AI 켜짐").waitFor();

  const alice = await context();
  await signin(alice, "alice", aCode);
  const bob = await context();
  await signin(bob, "bob", bCode);
  const visitor = await context();
  await signin(visitor, "visitor");
  await visitor.getByRole("heading", {name: "초대 코드 확인"}).waitFor();
  assert.equal((await visitor.request.get(origin + "/api/hosted/reports")).status(), 401);

  await alice.getByLabel("평가 기준일").fill("2025-02-01");
  await alice.getByLabel("거래소 1").selectOption("NASDAQ");
  await alice.getByLabel("종목 코드 1").fill("FAMALPHA");
  await alice.getByLabel("수량 1").fill("2");
  await alice.getByLabel("주당 가격 1").fill("10");
  await alice.getByLabel("USD/KRW 환율").fill("1400");
  await alice.getByRole("button", {name: "종목 추가"}).click();
  await alice.getByLabel("거래소 2").selectOption("NYSE");
  await alice.getByLabel("종목 코드 2").fill("FAMBETA");
  await alice.getByLabel("수량 2").fill("1");
  await alice.getByLabel("주당 가격 2").fill("25");
  await alice.getByRole("button", {name: "포트폴리오 저장"}).click();
  await alice.getByRole("status").getByText("포트폴리오를 저장했습니다.").waitFor();
  await alice.getByRole("button", {name: "기본 보고서 생성·저장"}).click();
  await alice.getByRole("heading", {name: "기본 보고서", exact: true}).waitFor();
  await alice.getByText("₩63,000", {exact: true}).waitFor();
  const reports = await (await alice.request.get(origin + "/api/hosted/reports")).json();
  const reportId = reports[0].id;
  assert.equal((await bob.request.post(origin + `/api/hosted/reports/${reportId}/export/json`,
    {data: {confirm: true}, headers: {Origin: origin}})).status(), 404);
  assert.equal((await alice.request.get(origin + `/api/hosted/reports/${reportId}/export/md`)).status(), 405);
  assert.equal((await alice.request.post(origin + `/api/hosted/reports/${reportId}/export/md`,
    {data: {confirm: true}, headers: {Origin: origin}})).status(), 200);

  await admin.getByRole("button", {name: "내 포트폴리오"}).click();
  await admin.getByRole("button", {name: "서비스 관리"}).click();
  await admin.getByRole("listitem").filter({hasText: "alice@example.test"}).getByRole("button", {name: "심층 분석 허용"}).click();
  await admin.getByRole("listitem").filter({hasText: "alice@example.test"}).getByText("심층 분석 허용", {exact: true}).waitFor();
  await alice.reload();
  await alice.getByRole("button", {name: "저장한 보고서"}).click();
  await alice.getByRole("button", {name: "열기"}).click();
  await alice.getByRole("button", {name: "소형 모델 요약"}).click();
  await alice.getByRole("heading", {name: "검증된 요약"}).waitFor();
  await alice.getByRole("button", {name: "심층 분석 실행"}).click();
  await alice.getByRole("heading", {name: "심층 분석", exact: true}).waitFor({timeout: 20_000});
  await alice.getByText("가상 기업·거시 연결", {exact: true}).first().waitFor();
  if (output) {
    await mkdir(output, {recursive: true});
    await alice.evaluate(() => scrollTo(0, 0));
    await alice.screenshot({path: resolve(output, "equity-lens-synthetic-report.png"), fullPage: true});
  }
  await alice.setViewportSize({width: 390, height: 844});
  assert.equal(await alice.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await alice.setViewportSize({width: 1440, height: 1000});

  const sensitiveColumn = "fixture-source-column-never-upload";
  const file = {name: "fixture.csv", mimeType: "text/csv", buffer: Buffer.from(
    "market,symbol,currency,as_of,value_krw,private_ref\nKOSPI,010009,KRW,2025-02-01,24000," + sensitiveColumn + "\n")};
  await bob.getByLabel("파일 가져오기").setInputFiles(file);
  await bob.getByRole("heading", {name: "파일 미리보기"}).waitFor();
  await bob.getByRole("button", {name: "취소", exact: true}).click();
  assert.equal(await (await bob.request.get(origin + "/api/hosted/portfolio")).json(), null);
  await bob.getByLabel("파일 가져오기").setInputFiles(file);
  await bob.getByRole("button", {name: "미리보기 적용"}).click();
  await bob.getByRole("button", {name: "포트폴리오 저장"}).click();
  await bob.getByRole("status").getByText("포트폴리오를 저장했습니다.").waitFor();
  await bob.getByRole("button", {name: "기본 보고서 생성·저장"}).click();
  await bob.getByLabel("평가 요약").getByText("₩24,000", {exact: true}).waitFor();
  await bob.getByRole("button", {name: "보고서 삭제"}).click();
  await bob.getByRole("button", {name: "삭제 확인", exact: true}).click();
  await bob.getByRole("heading", {name: "보고서 보관함"}).waitFor();
  assert.deepEqual(await (await bob.request.get(origin + "/api/hosted/reports")).json(), []);

  const fakeKey = "mock-fred-browserFixture";
  const phrase = "browser synthetic passphrase";
  await alice.getByRole("button", {name: "데이터 연결"}).click();
  await alice.getByRole("button", {name: "모의 키 등록"}).click();
  await alice.getByLabel("FRED 모의 키").fill(fakeKey);
  await alice.getByLabel("암호 문구").fill(phrase);
  await alice.getByRole("button", {name: "암호화해 저장"}).click();
  await alice.getByText("해제됨", {exact: true}).waitFor();
  const vault = await alice.evaluate(() => Object.entries(localStorage).find(([key]) => key.startsWith("equity-lens:data-vault:")));
  assert.ok(vault);
  assert.doesNotMatch(vault[1], /browserFixture|passphrase/);
  const ciphertext = JSON.parse(vault[1]).ciphertext;
  await alice.getByRole("button", {name: "잠그기", exact: true}).click();
  await alice.getByRole("button", {name: "보관함 해제"}).click();
  await alice.getByLabel("암호 문구").fill(phrase);
  await alice.getByRole("button", {name: "해제 확인"}).click();
  await alice.getByRole("button", {name: "모의 연결 확인"}).click();
  await alice.getByText("모의 키 형식 확인 완료").waitFor();
  if (output) await alice.screenshot({path: resolve(output, "equity-lens-device-vault.png"), fullPage: true});
  await alice.getByRole("button", {name: "로그아웃"}).click();
  await alice.getByRole("link", {name: "bob", exact: true}).waitFor();
  await alice.getByRole("link", {name: "bob", exact: true}).click();
  await alice.getByRole("button", {name: "내 공간 열기"}).click();
  await alice.getByRole("button", {name: "데이터 연결"}).click();
  await alice.getByText("설정 전", {exact: true}).waitFor();
  await bob.getByRole("button", {name: "계정 설정"}).click();
  await bob.getByRole("button", {name: "계정 삭제", exact: true}).click();
  await bob.getByRole("button", {name: "계정과 저장물 삭제 확인"}).click();
  await bob.getByRole("link", {name: "ChatGPT로 로그인"}).waitFor();
  assert.equal((await bob.request.get(origin + "/api/hosted/reports")).status(), 401);

  assert.equal(allTraffic.every(item => item.url.startsWith(origin)), true);
  const transmissions = allTraffic.map(item => item.data).join("\n");
  for (const value of [fakeKey, phrase, ciphertext, sensitiveColumn]) assert.equal(transmissions.includes(value), false);
  assert.deepEqual(errors, []);
  console.log("Chromium verified login through a Host-rewriting proxy, 2 invited accounts, isolation, manual/CSV reports, mocked AI, deletion and vault behavior.");
} finally {
  await browser?.close();
  await new Promise(done => proxy.close(done));
  server.kill();
  if (server.exitCode === null) await new Promise(done => server.once("exit", done));
  await rm(testRoot, {recursive: true, force: true});
}
