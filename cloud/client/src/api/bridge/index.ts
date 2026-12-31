import { logger } from '@lark-apaas/client-toolkit/logger';
import { axiosForBackend } from '@lark-apaas/client-toolkit/utils/getAxiosForBackend';
import type {
  BridgeOverviewResponse,
  CommandEnqueuedResponse,
  CommandUpdatedResponse,
  RespondInteractionRequest,
  SendPromptRequest,
  SessionDetailResponse,
  UpdatePendingCommandRequest,
  UpdateSessionNotifyRequest,
  UpdateSessionNotifyResponse,
} from '@shared/api.interface';

function getRuntimeBasePath(): string {
  if (typeof window === 'undefined') {
    return '';
  }
  const winBase = (window as Window & { __BASENAME__?: unknown }).__BASENAME__;
  if (typeof winBase === 'string') {
    const trimmed = winBase.trim();
    if (trimmed.startsWith('/') && !/^\/[\/\\]/.test(trimmed) && trimmed !== '/') {
      return trimmed.replace(/\/+$/, '');
    }
  }
  const match = /^(\/(?:app|spark\/p)\/[^/]+)/.exec(window.location.pathname);
  return match ? match[1] : '';
}

function resolveApiPath(path: string): string {
  const currentBase = String(axiosForBackend.defaults.baseURL ?? '').replace(/\/+$/, '');
  if (currentBase && currentBase !== '/') {
    return path;
  }
  const runtimeBase = getRuntimeBasePath();
  return runtimeBase ? `${runtimeBase}${path}` : path;
}

function assertValidResponse<T>(
  response: { status: number; data: T },
  validator?: (data: T) => boolean,
): T {
  if (response.status === 403) {
    throw Object.assign(new Error('HTTP 403'), { status: 403, response });
  }
  if (response.status < 200 || response.status >= 300) {
    throw Object.assign(new Error(`HTTP ${response.status}`), {
      status: response.status,
      response,
    });
  }
  const data = response.data;
  if (!data || typeof data !== 'object' || (validator && !validator(data))) {
    throw new Error('接口返回了非预期响应，请确认通过已发布的线上链接打开并完成飞书登录');
  }
  return data;
}

export async function fetchOverview(
  signal?: AbortSignal,
): Promise<BridgeOverviewResponse> {
  try {
    const response = await axiosForBackend.get<BridgeOverviewResponse>(
      resolveApiPath('/api/bridge/overview'),
      { signal },
    );
    return assertValidResponse(response, (data: BridgeOverviewResponse) =>
      Array.isArray(data.sessions),
    );
  } catch (error: unknown) {
    if (!signal?.aborted) {
      logger.error('获取活跃会话列表失败', error);
    }
    throw error;
  }
}

export async function fetchSessionDetail(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionDetailResponse> {
  try {
    const encoded = encodeURIComponent(sessionId);
    const response = await axiosForBackend.get<SessionDetailResponse>(
      resolveApiPath(`/api/bridge/sessions/${encoded}`),
      { signal },
    );
    return assertValidResponse(response, (data: SessionDetailResponse) =>
      Boolean(data.session && typeof data.session.sessionId === 'string'),
    );
  } catch (error: unknown) {
    if (!signal?.aborted) {
      logger.error('获取会话详情失败', error);
    }
    throw error;
  }
}

export async function refreshSession(
  sessionId: string,
): Promise<CommandEnqueuedResponse> {
  try {
    const encoded = encodeURIComponent(sessionId);
    const response = await axiosForBackend.post<CommandEnqueuedResponse>(
      resolveApiPath(`/api/bridge/sessions/${encoded}/refresh`),
      {},
    );
    return assertValidResponse(response);
  } catch (error: unknown) {
    logger.error('触发会话历史刷新失败', error);
    throw error;
  }
}

export async function sendPrompt(
  sessionId: string,
  payload: SendPromptRequest,
): Promise<CommandEnqueuedResponse> {
  try {
    const encoded = encodeURIComponent(sessionId);
    const response = await axiosForBackend.post<CommandEnqueuedResponse>(
      resolveApiPath(`/api/bridge/sessions/${encoded}/prompt`),
      payload,
    );
    return assertValidResponse(response);
  } catch (error: unknown) {
    logger.error('发送远程指令失败', error);
    throw error;
  }
}

export async function cancelTurn(
  sessionId: string,
): Promise<CommandEnqueuedResponse> {
  try {
    const encoded = encodeURIComponent(sessionId);
    const response = await axiosForBackend.post<CommandEnqueuedResponse>(
      resolveApiPath(`/api/bridge/sessions/${encoded}/cancel`),
      {},
    );
    return assertValidResponse(response);
  } catch (error: unknown) {
    logger.error('停止当前执行轮次失败', error);
    throw error;
  }
}

export async function respondInteraction(
  sessionId: string,
  payload: RespondInteractionRequest,
): Promise<CommandEnqueuedResponse> {
  try {
    const encoded = encodeURIComponent(sessionId);
    const response = await axiosForBackend.post<CommandEnqueuedResponse>(
      resolveApiPath(`/api/bridge/sessions/${encoded}/respond`),
      payload,
    );
    return assertValidResponse(response);
  } catch (error: unknown) {
    logger.error('提交交互响应失败', error);
    throw error;
  }
}

export async function updateSessionNotify(
  sessionId: string,
  payload: UpdateSessionNotifyRequest,
): Promise<UpdateSessionNotifyResponse> {
  try {
    const encoded = encodeURIComponent(sessionId);
    const response = await axiosForBackend.post<UpdateSessionNotifyResponse>(
      resolveApiPath(`/api/bridge/sessions/${encoded}/notify`),
      payload,
    );
    return assertValidResponse(response, (data: UpdateSessionNotifyResponse) =>
      Boolean(data.session && typeof data.session.sessionId === 'string'),
    );
  } catch (error: unknown) {
    logger.error('更新会话提醒开关失败', error);
    throw error;
  }
}

export async function updatePendingCommand(
  sessionId: string,
  commandId: string,
  payload: UpdatePendingCommandRequest,
): Promise<CommandUpdatedResponse> {
  try {
    const encodedSid = encodeURIComponent(sessionId);
    const encodedCmd = encodeURIComponent(commandId);
    const response = await axiosForBackend.patch<CommandUpdatedResponse>(
      resolveApiPath(`/api/bridge/sessions/${encodedSid}/commands/${encodedCmd}`),
      payload,
    );
    return assertValidResponse(response, (data: CommandUpdatedResponse) =>
      Boolean(data.command && typeof data.command.id === 'string'),
    );
  } catch (error: unknown) {
    logger.error('修改排队指令失败', error);
    throw error;
  }
}

export async function cancelPendingCommand(
  sessionId: string,
  commandId: string,
): Promise<CommandUpdatedResponse> {
  try {
    const encodedSid = encodeURIComponent(sessionId);
    const encodedCmd = encodeURIComponent(commandId);
    const response = await axiosForBackend.delete<CommandUpdatedResponse>(
      resolveApiPath(`/api/bridge/sessions/${encodedSid}/commands/${encodedCmd}`),
    );
    return assertValidResponse(response, (data: CommandUpdatedResponse) =>
      Boolean(data.command && typeof data.command.id === 'string'),
    );
  } catch (error: unknown) {
    logger.error('撤回排队指令失败', error);
    throw error;
  }
}
