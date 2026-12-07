import { useId } from "react";
import { NavLink } from "react-router-dom";
import {
  BarChart3,
  BellRing,
  Boxes,
  Database,
  DatabaseBackup,
  FileTerminal,
  KeyRound,
  RadioTower,
  Receipt,
  ScrollText,
  SlidersHorizontal,
  TerminalSquare,
  UsersRound,
} from "lucide-react";
import type { NavBadgeKey, NavBadges, SessionInfo } from "../api/types";
import { navBadgeView } from "@/lib/navBadges";
import { NavBadge } from "@/ui";
import { cn } from "@/lib/utils";

export interface NavItem {
  to: string;
  label: string;
  icon: typeof Database;
  end?: boolean;
  /** 操作员（含 admin）也可见；缺省 = 仅 admin。与路由守卫同一门槛。 */
  operator?: boolean;
  /** 角标数据源键（见 `GET /api/nav-badges`）；缺省 = 该项不挂角标。 */
  badgeKey?: NavBadgeKey;
}

/** 桌面端一级导航，按使用频率排序。 */
export const NAV: NavItem[] = [
  { to: "/", label: "凭证管理", icon: Database, end: true, badgeKey: "credentials" },
  { to: "/stats", label: "用量统计", icon: BarChart3 },
  { to: "/playground", label: "Playground", icon: TerminalSquare },
  { to: "/api-keys", label: "API Key", icon: KeyRound, badgeKey: "api_keys" },
];

/**
 * 管理类页面。默认仅 admin 可见；标了 `operator` 的项对操作员也开放。
 *
 * 门槛与后端一致：admin-only 的项（用户管理 / 审计 / 告警 / 任务与配置）
 * 对应 `require_admin`，`operator` 项（上游状态 / 模型列表）对应
 * `require_operator`。露出入口而不给权限只会误导。
 *
 * `badgeKey` 同样按角色裁剪（见 `GET /api/nav-badges`）：后端不下发的键前端
 * 自然不渲染角标，无需在这里重复判角色。
 */
export const ADMIN_NAV: NavItem[] = [
  { to: "/users", label: "用户管理", icon: UsersRound, badgeKey: "users" },
  { to: "/audit", label: "审计日志", icon: ScrollText },
  { to: "/logs", label: "服务端日志", icon: FileTerminal },
  { to: "/alerts", label: "运维告警", icon: BellRing, badgeKey: "alerts" },
  { to: "/backups", label: "备份与恢复", icon: DatabaseBackup },
  { to: "/upstream", label: "上游状态", icon: RadioTower, operator: true, badgeKey: "upstream" },
  { to: "/billing", label: "月度账单", icon: Receipt, operator: true },
  { to: "/models", label: "模型列表", icon: Boxes, operator: true,
    badgeKey: "model_catalog_stale" },
  { to: "/settings", label: "任务与配置", icon: SlidersHorizontal, badgeKey: "tasks" },
];

/** 品牌标记：Neon2API 钛金黑曜石徽标（随管理台亮/暗主题自动切换亮银与暗钛质感）。 */
export function BrandMark({ className }: { className?: string }) {
  const uid = useId().replace(/:/g, "");
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center justify-center overflow-hidden rounded-lg shadow-sm",
        className,
      )}
      aria-hidden
    >
      {/* 亮色主题：亮银钛金属质感 */}
      <svg
        viewBox="0 0 80 80"
        className="size-full dark:hidden"
        xmlns="http://www.w3.org/2000/svg"
      >
        <defs>
          <clipPath id={`${uid}-lc`}><rect width="80" height="80" rx="20" /></clipPath>
          <linearGradient id={`${uid}-lm`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#FFFFFF" />
            <stop offset="50%" stopColor="#F4F4F5" />
            <stop offset="100%" stopColor="#E4E4E7" />
          </linearGradient>
          <linearGradient id={`${uid}-la`} x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#0D9488" />
            <stop offset="50%" stopColor="#0284C7" />
            <stop offset="100%" stopColor="#4F46E5" />
          </linearGradient>
        </defs>
        <g clipPath={`url(#${uid}-lc)`}>
          <rect width="80" height="80" fill={`url(#${uid}-lm)`} />
          <polygon points="0,0 56,0 18,80 0,80" fill="#FFFFFF" fillOpacity="0.65" />
          <path d="M27 29L35 17H40.5L32.5 29H27Z" fill={`url(#${uid}-la)`} />
          <path d="M39.5 29L47.5 17H53L45 29H39.5Z" fill="#18181B" fillOpacity="0.9" />
          <text
            x="40"
            y="56"
            textAnchor="middle"
            fill="#18181B"
            fontFamily="ui-sans-serif, system-ui, -apple-system, sans-serif"
            fontSize="18.5"
            fontWeight="800"
            letterSpacing="0.4"
          >
            Neon
          </text>
          <rect x="29" y="63" width="22" height="2.4" rx="1.2" fill={`url(#${uid}-la)`} />
        </g>
        <rect x="1" y="1" width="78" height="78" rx="19" fill="none" stroke="#CBD5E1" strokeWidth="2" />
      </svg>
      {/* 暗色主题：黑曜石钛金属质感 */}
      <svg
        viewBox="0 0 80 80"
        className="hidden size-full dark:block"
        xmlns="http://www.w3.org/2000/svg"
      >
        <defs>
          <clipPath id={`${uid}-dc`}><rect width="80" height="80" rx="20" /></clipPath>
          <linearGradient id={`${uid}-dm`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#27272A" />
            <stop offset="38%" stopColor="#111114" />
            <stop offset="100%" stopColor="#070709" />
          </linearGradient>
          <linearGradient id={`${uid}-da`} x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#5EEAD4" />
            <stop offset="50%" stopColor="#38BDF8" />
            <stop offset="100%" stopColor="#818CF8" />
          </linearGradient>
          <linearGradient id={`${uid}-dt`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#FAFAFA" />
            <stop offset="100%" stopColor="#A1A1AA" />
          </linearGradient>
        </defs>
        <g clipPath={`url(#${uid}-dc)`}>
          <rect width="80" height="80" fill={`url(#${uid}-dm)`} />
          <polygon points="0,0 56,0 18,80 0,80" fill="#FFFFFF" fillOpacity="0.1" />
          <path d="M27 29L35 17H40.5L32.5 29H27Z" fill={`url(#${uid}-da)`} />
          <path d="M39.5 29L47.5 17H53L45 29H39.5Z" fill="#FAFAFA" fillOpacity="0.92" />
          <text
            x="40"
            y="56"
            textAnchor="middle"
            fill={`url(#${uid}-dt)`}
            fontFamily="ui-sans-serif, system-ui, -apple-system, sans-serif"
            fontSize="18.5"
            fontWeight="800"
            letterSpacing="0.4"
          >
            Neon
          </text>
          <rect x="29" y="63" width="22" height="2.4" rx="1.2" fill={`url(#${uid}-da)`} />
        </g>
        <rect x="1" y="1" width="78" height="78" rx="19" fill="none" stroke="#52525B" strokeWidth="2" />
      </svg>
    </span>
  );
}

function NavEntry({
  item,
  badges,
  onNavigate,
}: {
  item: NavItem;
  badges?: NavBadges;
  onNavigate?: () => void;
}) {
  const badge = item.badgeKey ? navBadgeView(item.badgeKey, badges) : null;
  return (
    <NavLink
      to={item.to}
      end={item.end}
      onClick={onNavigate}
      className={({ isActive }) =>
        cn(
          "group/nav flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm transition-colors",
          isActive
            ? "bg-primary/10 font-medium text-primary ring-1 ring-primary/20"
            : "text-muted-foreground hover:bg-muted hover:text-foreground",
        )
      }
    >
      <item.icon className="size-4 shrink-0" />
      <span className="truncate">{item.label}</span>
      {badge && <NavBadge value={badge.value} tone={badge.tone} label={badge.label} />}
    </NavLink>
  );
}

/** 分组标题。 */
function GroupLabel({ children }: { children: React.ReactNode }) {
  return (
    <div className="px-2.5 pt-4 pb-1.5 text-[11px] font-semibold tracking-widest text-muted-foreground/80 uppercase">
      {children}
    </div>
  );
}

/**
 * 导航主体（分组导航）。
 *
 * 桌面端常驻侧栏；移动端同一份内容放进顶栏抽屉里复用（onNavigate 在跳转后关抽屉）。
 * 管理组对 admin 全量可见、对 operator 只显示 `operator` 项（与路由守卫同一口径），
 * viewer 整组不可见。
 * 仓库入口在顶栏（Layout），不在这里。
 *
 * `badges` 由 Layout 的 `useNavBadges` 下发（未加载 / 失败时为 undefined → 全部
 * 不渲染角标）；角色裁剪已在后端完成，这里不做二次判断。
 */
export function SidebarNav({
  session,
  badges,
  onNavigate,
}: {
  session: SessionInfo;
  badges?: NavBadges;
  onNavigate?: () => void;
}) {
  const adminNav = ADMIN_NAV.filter(
    (item) => session.is_admin || (session.is_operator && item.operator),
  );
  return (
    <nav className="flex flex-1 flex-col gap-0.5 overflow-y-auto px-2 py-2" aria-label="主导航">
      <GroupLabel>控制台</GroupLabel>
      {NAV.map((item) => (
        <NavEntry key={item.to} item={item} badges={badges} onNavigate={onNavigate} />
      ))}
      {adminNav.length > 0 && (
        <>
          <GroupLabel>管理</GroupLabel>
          {adminNav.map((item) => (
            <NavEntry key={item.to} item={item} badges={badges} onNavigate={onNavigate} />
          ))}
        </>
      )}
    </nav>
  );
}
