/**
 * 从接口错误中取出给用户看的文案（catch、toast.error、页面错误态统一用它）。
 *
 * 后端异常结构：{ error: { code, message, details?, fieldErrors?: { 字段: ['错误'] } } }，顶层没有 message。
 * 读取顺序：HTTP 401/403 鉴权语义 → error.response.data.error.message（含校验数组展开）→ 第一条 fieldErrors → 兜底文案。
 */
interface ApiErrorBody {
  error?: {
    code?: string;
    message?: string;
    details?: string;
    fieldErrors?: Record<string, string[] | undefined>;
  };
}

function extractValidationMessage(details: string | undefined): string | null {
  if (!details) {
    return null;
  }
  try {
    const parsed = JSON.parse(details) as { message?: unknown };
    if (Array.isArray(parsed.message)) {
      const first = parsed.message.find(
        (m: unknown) => typeof m === 'string' && m.trim().length > 0,
      );
      if (typeof first === 'string') {
        return first;
      }
    }
  } catch {
    return null;
  }
  return null;
}

export function getHttpErrorStatus(error: unknown): number | null {
  if (typeof error !== 'object' || error === null) {
    return null;
  }
  const directStatus = (error as { status?: unknown }).status;
  if (typeof directStatus === 'number') {
    return directStatus;
  }
  const respStatus = (error as { response?: { status?: unknown } }).response?.status;
  return typeof respStatus === 'number' ? respStatus : null;
}

export function getApiErrorMessage(
  error: unknown,
  fallback = '操作失败，请稍后重试',
): string {
  if (typeof error !== 'object' || error === null) {
    return fallback;
  }
  const status = getHttpErrorStatus(error);
  const body = (error as { response?: { data?: ApiErrorBody } }).response?.data;
  const detail = body?.error;

  if (typeof detail?.message === 'string' && detail.message.trim()) {
    if (detail.message === 'Bad Request Exception') {
      const extracted = extractValidationMessage(detail.details);
      if (extracted) {
        return extracted;
      }
    }
    return detail.message;
  }

  for (const messages of Object.values(detail?.fieldErrors ?? {})) {
    const first = Array.isArray(messages)
      ? messages.find((m: unknown) => typeof m === 'string' && m.trim().length > 0)
      : undefined;
    if (first) {
      return first;
    }
  }

  if (status === 401) {
    return '飞书登录态已失效，请重新打开应用';
  }
  if (status === 403) {
    return '当前账号无访问权限，请联系应用所有者核对授权白名单';
  }
  if (status === 404) {
    return '目标会话不存在或已清理';
  }

  return fallback;
}
