/** 工作台消息提醒的本地状态：已清除的消息 id 与最近一次检查到的更新版本。 */

const DISMISSED_KEY = "dramatools.notifications.dismissed.v1";
const UPDATE_KEY = "dramatools.notifications.update.v1";
const MAX_DISMISSED = 300;

export interface UpdateNotice {
  version: string;
  notes?: string;
}

function parseStringArray(raw: string | null): string[] {
  if (!raw) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (item): item is string => typeof item === "string" && item.length > 0,
    );
  } catch {
    return [];
  }
}

export function readDismissedNotifications(): Set<string> {
  try {
    return new Set(parseStringArray(localStorage.getItem(DISMISSED_KEY)));
  } catch {
    // 隐私模式或存储被禁用时降级为不持久化，页面仍需正常展示
    return new Set();
  }
}

export function dismissNotifications(ids: string[]): Set<string> {
  const merged = new Set(readDismissedNotifications());
  for (const id of ids) {
    if (id) merged.add(id);
  }
  // 新清除的 id 追加在尾部，保留最后 300 条即可丢弃最旧的记录
  const trimmed = Array.from(merged).slice(-MAX_DISMISSED);
  try {
    localStorage.setItem(DISMISSED_KEY, JSON.stringify(trimmed));
  } catch {
    // 写失败时仍返回合并结果，保证本次会话内清除立即生效
  }
  return new Set(trimmed);
}

export function publishUpdateNotice({ version, notes }: UpdateNotice): void {
  const notice: UpdateNotice = { version };
  if (notes) notice.notes = notes;
  try {
    localStorage.setItem(UPDATE_KEY, JSON.stringify(notice));
  } catch {
    // 更新提醒只是辅助入口，持久化失败不应打断更新流程
  }
}

export function readUpdateNotice(): UpdateNotice | null {
  let raw: string | null;
  try {
    raw = localStorage.getItem(UPDATE_KEY);
  } catch {
    return null;
  }
  if (!raw) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return null;
    const candidate = parsed as Record<string, unknown>;
    if (typeof candidate.version !== "string" || candidate.version === "") {
      return null;
    }
    const notice: UpdateNotice = { version: candidate.version };
    if (typeof candidate.notes === "string" && candidate.notes !== "") {
      notice.notes = candidate.notes;
    }
    return notice;
  } catch {
    return null;
  }
}
