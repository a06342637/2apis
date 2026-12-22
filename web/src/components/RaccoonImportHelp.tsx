import { useState } from "react";
import { copyText } from "../lib/clipboard";

/**
 * 小浣熊 F12 Console 一键提取命令：
 * 1. 优先尝试从 document.cookie 的 `xhx_token` 或 localStorage/sessionStorage 提取 JWT；
 * 2. 顺带调用同域 `/api/web/auth/v1/user_info` 获取手机号与 uid（命名优先手机号、兜底 uid）；
 * 3. 若站点开启 HttpOnly 导致 JS 读不到 Cookie，返回明确的中文提示（引导 Copy as cURL 或
 *    Application → Cookies 复制 `xhx_token`，后端导入后同样会自动拉取手机号/UID 命名）。
 */
export const RACCOON_EXTRACT_COMMAND =
  '(async()=>{const pick=s=>{const m=s.match(/(?:^|;\\s*)xhx_token=([^;]+)/);return m?decodeURIComponent(m[1]).trim():""};let at=pick(document.cookie);if(!at){for(const st of[localStorage,sessionStorage]){for(const k of["xhx_token","access_token","token"]){const v=(st.getItem(k)||"").trim();if(v&&v.split(".").length===3){at=v;break}}if(at)break}}const r=await fetch("/api/web/auth/v1/user_info",{credentials:"include",headers:at?{Authorization:"Bearer "+at}:{}}).then(x=>x.json()).catch(()=>({}));const d=(r&&r.data)||{},u=(d.user&&typeof d.user==="object")?d.user:{};const phone=String(d.phone||d.phone_number||d.mobile||u.phone||u.phone_number||u.mobile||"").trim();let uid=String(d.uid||d.user_id||d.id||u.uid||u.user_id||"").trim();if(!at){const tip="xhx_token 为 HttpOnly Cookie，JS 无法直接读取：请在 Network 任意 xiaohuanxiong.com 请求上右键 Copy as cURL (bash)，或在 Application → Cookies 复制 xhx_token 后直接粘贴导入（后端会自动按手机号/UID 命名并领分）";console.warn(tip);return{ok:false,httpOnly:true,phone,uid,tip}}const seg=(at.split(".")[1]||"").replace(/-/g,"+").replace(/_/g,"/");let p={};try{p=JSON.parse(atob(seg+"=".repeat((4-seg.length%4)%4)))}catch{}uid=uid||String(p.sub||p.uid||"");const out={provider:"raccoon",nickname:phone||uid,tags:[],credential:{access_token:at,uid,expires_at:Math.floor(p.exp||0),...(phone?{phone}:{})}};const text=JSON.stringify(out);if(typeof copy==="function"){copy(text)}else if(navigator.clipboard){await navigator.clipboard.writeText(text).catch(()=>{})}console.log(text);return{ok:true,nickname:out.nickname,uid,expires_at:out.credential.expires_at}})()';

export function buildRaccoonAuthorizeUrl(): string {
  const bytes = new Uint8Array(32);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  const state = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `https://xiaohuanxiong.com/authorize?login_source=desktop&state=${state}&appname=raccoon&lang=zh-Hans`;
}

export function RaccoonImportHelp({ replacing = false }: { replacing?: boolean }) {
  const [copyLabel, setCopyLabel] = useState("点击代码复制");
  const command = RACCOON_EXTRACT_COMMAND;
  return (
    <div className="space-y-2 text-xs text-muted-foreground" data-testid="raccoon-import-help">
      <p>
        建议新开<strong>无痕窗口</strong>前往{" "}
        <a
          href="https://xiaohuanxiong.com"
          target="_blank"
          rel="noopener noreferrer"
          className="underline underline-offset-2"
        >
          打开小浣熊官网
        </a>
        ，登录进首页后按 F12 → Console 运行下面命令；返回 <code>ok: true</code>{" "}
        即已自动复制到剪贴板（含手机号 / UID 自动命名），直接粘贴导入即可。
      </p>
      <button
        type="button"
        data-testid="raccoon-copy-command"
        aria-label="复制小浣熊凭证获取命令"
        className="block w-full cursor-copy rounded border border-border p-2 text-left hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        onClick={async () =>
          setCopyLabel((await copyText(command)) ? "已复制" : "复制失败，请选中代码手动复制")
        }
      >
        <code className="block select-text whitespace-pre-wrap break-all">{command}</code>
        <span className="mt-1 block text-[11px] text-primary" role="status">
          {copyLabel}
        </span>
      </button>
      <p>
        如果站点把 <code>xhx_token</code> 设为 HttpOnly 导致脚本读不到 Cookie，可直接在
        DevTools → Network 任意请求右键 <strong>Copy as cURL (bash)</strong>，或在 Application →
        Cookies 复制 <code>xhx_token</code> 后直接粘贴；后端导入时同样会自动拉取用户信息并按
        <strong>手机号优先、兜底 UID</strong> 自动命名。
      </p>
      {!replacing && (
        <p>
          首次导入会自动领取桌面端（+3000）与移动端（+3000）新人积分（注册礼包 3000
          由上游自动发放）；后续也可在账号行内 <code>…</code> →「新人三端积分」单独查看与补领。
          续签与领分策略可在「任务与配置 → 网关配置 → 小浣熊账号」调整。
        </p>
      )}
    </div>
  );
}
