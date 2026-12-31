import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { bridgeApi } from '@client/src/api';
import { getHttpErrorStatus } from '@client/src/lib/api-error';
import type {
  BridgeOverviewResponse,
  BridgeSessionView,
  CommandEnqueuedResponse,
  CommandUpdatedResponse,
  RespondInteractionRequest,
  SendPromptRequest,
  SessionDetailResponse,
  UpdatePendingCommandRequest,
  UpdateSessionNotifyResponse,
} from '@shared/api.interface';

export const BRIDGE_QUERY_KEYS = {
  overview: ['bridge', 'overview'] as const,
  session: (sessionId: string) => ['bridge', 'session', sessionId] as const,
  notifyMutation: ['bridge', 'notify'] as const,
};

function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  const status = getHttpErrorStatus(error);
  if (status === 400 || status === 401 || status === 403 || status === 404) {
    return false;
  }
  return failureCount < 2;
}

export function useBridgeOverview() {
  const queryClient = useQueryClient();
  return useQuery<BridgeOverviewResponse>({
    queryKey: BRIDGE_QUERY_KEYS.overview,
    queryFn: ({ signal }) => bridgeApi.fetchOverview(signal),
    retry: shouldRetryQuery,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      if (query.state.status === 'error') {
        return false;
      }
      if (queryClient.isMutating({ mutationKey: BRIDGE_QUERY_KEYS.notifyMutation }) > 0) {
        return false;
      }
      const data = query.state.data;
      if (!data) {
        return 4000;
      }
      const hasActive = data.sessions.some(
        (s: BridgeSessionView) =>
          s.runState === 'running' ||
          s.runState === 'waiting' ||
          s.pendingInteraction !== null ||
          s.streamingDraft !== null,
      );
      return hasActive ? 2500 : 6000;
    },
  });
}

export function useBridgeSession(sessionId: string) {
  const queryClient = useQueryClient();
  return useQuery<SessionDetailResponse>({
    queryKey: BRIDGE_QUERY_KEYS.session(sessionId),
    queryFn: ({ signal }) => bridgeApi.fetchSessionDetail(sessionId, signal),
    enabled: Boolean(sessionId),
    retry: shouldRetryQuery,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      if (query.state.status === 'error') {
        return false;
      }
      if (queryClient.isMutating({ mutationKey: BRIDGE_QUERY_KEYS.notifyMutation }) > 0) {
        return false;
      }
      const data = query.state.data;
      if (!data) {
        return 1500;
      }
      const isBusy =
        data.session.runState === 'running' ||
        data.session.runState === 'waiting' ||
        data.session.pendingInteraction !== null ||
        data.session.streamingDraft !== null ||
        data.pendingCommands.length > 0;
      return isBusy ? 900 : 4000;
    },
  });
}

export function useSendPrompt(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation<CommandEnqueuedResponse, unknown, SendPromptRequest>({
    mutationFn: (payload: SendPromptRequest) => bridgeApi.sendPrompt(sessionId, payload),
    retry: false,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) });
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.overview });
    },
  });
}

export function useUpdatePendingCommand(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation<
    CommandUpdatedResponse,
    unknown,
    { commandId: string; payload: UpdatePendingCommandRequest }
  >({
    mutationFn: ({ commandId, payload }) =>
      bridgeApi.updatePendingCommand(sessionId, commandId, payload),
    retry: false,
    onSuccess: (res, { commandId }) => {
      queryClient.setQueryData<SessionDetailResponse>(
        BRIDGE_QUERY_KEYS.session(sessionId),
        (old) =>
          old
            ? {
                ...old,
                pendingCommands: old.pendingCommands.map((cmd) =>
                  cmd.id === commandId ? res.command : cmd,
                ),
              }
            : old,
      );
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) });
    },
  });
}

export function useCancelPendingCommand(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation<CommandUpdatedResponse, unknown, string>({
    mutationFn: (commandId: string) =>
      bridgeApi.cancelPendingCommand(sessionId, commandId),
    retry: false,
    onSuccess: (_res, commandId) => {
      queryClient.setQueryData<SessionDetailResponse>(
        BRIDGE_QUERY_KEYS.session(sessionId),
        (old) =>
          old
            ? {
                ...old,
                pendingCommands: old.pendingCommands.filter(
                  (cmd) => cmd.id !== commandId,
                ),
              }
            : old,
      );
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) });
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.overview });
    },
  });
}

export function useCancelTurn(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation<CommandEnqueuedResponse, unknown, void>({
    mutationFn: () => bridgeApi.cancelTurn(sessionId),
    retry: false,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) });
    },
  });
}

export function useRefreshSession(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation<CommandEnqueuedResponse, unknown, void>({
    mutationFn: () => bridgeApi.refreshSession(sessionId),
    retry: false,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) });
    },
  });
}

export function useRespondInteraction(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation<CommandEnqueuedResponse, unknown, RespondInteractionRequest>({
    mutationFn: (payload: RespondInteractionRequest) =>
      bridgeApi.respondInteraction(sessionId, payload),
    retry: false,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) });
      void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.overview });
    },
  });
}

function patchSessionNotifyInCache(
  queryClient: ReturnType<typeof useQueryClient>,
  sessionId: string,
  notifyEnabled: boolean,
): void {
  queryClient.setQueryData<BridgeOverviewResponse>(
    BRIDGE_QUERY_KEYS.overview,
    (old) =>
      old
        ? {
            ...old,
            sessions: old.sessions.map((s: BridgeSessionView) =>
              s.sessionId === sessionId ? { ...s, notifyEnabled } : s,
            ),
          }
        : old,
  );
  queryClient.setQueryData<SessionDetailResponse>(
    BRIDGE_QUERY_KEYS.session(sessionId),
    (old) =>
      old ? { ...old, session: { ...old.session, notifyEnabled } } : old,
  );
}

export function useUpdateSessionNotify() {
  const queryClient = useQueryClient();
  return useMutation<
    UpdateSessionNotifyResponse,
    unknown,
    { sessionId: string; notifyEnabled: boolean },
    { prevNotifyEnabled?: boolean }
  >({
    mutationKey: BRIDGE_QUERY_KEYS.notifyMutation,
    mutationFn: ({ sessionId, notifyEnabled }) =>
      bridgeApi.updateSessionNotify(sessionId, { notifyEnabled }),
    retry: false,
    onMutate: async ({ sessionId, notifyEnabled }) => {
      await Promise.all([
        queryClient.cancelQueries({ queryKey: BRIDGE_QUERY_KEYS.overview }),
        queryClient.cancelQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) }),
      ]);
      const prevDetail = queryClient.getQueryData<SessionDetailResponse>(
        BRIDGE_QUERY_KEYS.session(sessionId),
      );
      const prevOverview = queryClient.getQueryData<BridgeOverviewResponse>(
        BRIDGE_QUERY_KEYS.overview,
      );
      const prevFromOverview = prevOverview?.sessions.find(
        (s: BridgeSessionView) => s.sessionId === sessionId,
      )?.notifyEnabled;
      const prevNotifyEnabled =
        prevDetail?.session.notifyEnabled ?? prevFromOverview ?? !notifyEnabled;

      patchSessionNotifyInCache(queryClient, sessionId, notifyEnabled);
      return { prevNotifyEnabled };
    },
    onError: (_err, { sessionId }, context) => {
      if (typeof context?.prevNotifyEnabled === 'boolean') {
        patchSessionNotifyInCache(queryClient, sessionId, context.prevNotifyEnabled);
      }
    },
    onSuccess: (res, { sessionId }) => {
      patchSessionNotifyInCache(queryClient, sessionId, res.session.notifyEnabled);
      if (res.session.sessionId && res.session.sessionId !== sessionId) {
        patchSessionNotifyInCache(
          queryClient,
          res.session.sessionId,
          res.session.notifyEnabled,
        );
      }
    },
    onSettled: (_data, _err, { sessionId }) => {
      if (queryClient.isMutating({ mutationKey: BRIDGE_QUERY_KEYS.notifyMutation }) <= 1) {
        void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.overview });
        void queryClient.invalidateQueries({ queryKey: BRIDGE_QUERY_KEYS.session(sessionId) });
      }
    },
  });
}
