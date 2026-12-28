/**
 * 前端公共日期时间格式化工具模块。
 */

/**
 * 将后端返回的 ISO-8601 时间字符串（如 2026-12-28T17:25:01+08:00）
 * 格式化为紧凑展示形式，减少表格横向挤压；完整带时区原文由 title 或详情抽屉展示。
 *
 * - includeSeconds=true：12-28 17:25:01
 * - includeSeconds=false：12-28 17:25
 */
export function formatShortDateTime(iso?: string | null, includeSeconds = true): string {
  if (!iso) return "-";
  const normalized = iso
    .replace(/^\d{4}-/, "")
    .replace("T", " ")
    .replace(/(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/, "");
  return includeSeconds ? normalized : normalized.replace(/:\d{2}$/, "");
}
