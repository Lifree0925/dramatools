const statusEl = document.getElementById("status");
const sendBtn = document.getElementById("send");
const copyBtn = document.getElementById("copy");

function show(text, ok) {
  statusEl.textContent = text;
  statusEl.className = ok ? "ok" : "err";
}

async function getCookieText() {
  const cookies = await chrome.cookies.getAll({ domain: "tiktok.com" });
  if (cookies.length === 0) {
    throw new Error("未检测到 TikTok 登录态，请先在 Chrome 登录 tiktok.com");
  }
  if (!cookies.some((c) => c.name === "sessionid")) {
    throw new Error("登录态中没有 sessionid，可能已过期，请重新登录 TikTok");
  }
  return cookies.map((c) => `${c.name}=${c.value}`).join("; ");
}

// popup 有焦点时 execCommand 可靠；navigator.clipboard 在部分环境需要额外权限
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

async function run(action) {
  sendBtn.disabled = true;
  copyBtn.disabled = true;
  try {
    const text = await getCookieText();
    if (action === "send") {
      show("发送中…", true);
      const resp = await fetch("http://127.0.0.1:8870/api/trending/login/manual", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (!resp.ok) {
        show("发送失败（应用未运行？），请改用「复制」", false);
        return;
      }
      const data = await resp.json();
      if (data.status === "ok" || data.has_cookie) {
        show("已发送，dramatools 已导入登录态", true);
      } else {
        show("发送失败：" + (data.message || "未知错误"), false);
      }
    } else {
      if (await copyText(text)) {
        show("已复制，在 dramatools 中点「从剪贴板导入」", true);
      } else {
        show("复制失败，请重试", false);
      }
    }
  } catch (err) {
    show(err && err.message ? err.message : String(err), false);
  } finally {
    sendBtn.disabled = false;
    copyBtn.disabled = false;
  }
}

sendBtn.addEventListener("click", () => run("send"));
copyBtn.addEventListener("click", () => run("copy"));
