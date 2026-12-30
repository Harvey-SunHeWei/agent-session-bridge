import {
  ForbiddenException,
  Injectable,
  Logger,
  UnauthorizedException,
  type CanActivate,
  type ExecutionContext,
} from '@nestjs/common';
import type { Request } from 'express';

function parseAllowedUserIds(): string[] {
  const raw = process.env.BRIDGE_ALLOWED_USER_IDS ?? '';
  return raw
    .split(',')
    .map((id: string) => id.trim())
    .filter((id: string) => id.length > 0);
}

/**
 * 纵深防御守卫：在平台 @NeedLogin() 与可见范围之外，强制校验请求者 userId 命中白名单。
 * 生产环境未配置 BRIDGE_ALLOWED_USER_IDS 时严格 fail-closed 拒绝，杜绝单点可见范围漂移致越权遥控。
 */
@Injectable()
export class BridgeOwnerGuard implements CanActivate {
  private readonly logger = new Logger(BridgeOwnerGuard.name);
  private warnedDevFallback = false;

  canActivate(context: ExecutionContext): boolean {
    const req = context.switchToHttp().getRequest<Request>();
    const userId = req.userContext?.userId;
    if (typeof userId !== 'string' || !userId.trim()) {
      throw new UnauthorizedException('请先通过飞书登录');
    }

    const allowedIds = parseAllowedUserIds();
    if (allowedIds.length === 0) {
      const frameworkEnv = (process.env.FORCE_FRAMEWORK_ENVIRONMENT ?? '').toLowerCase();
      const isLocalDev =
        process.env.NODE_ENV === 'development' &&
        frameworkEnv !== 'online' &&
        frameworkEnv !== 'pre';
      if (!isLocalDev) {
        this.logger.error(
          'BRIDGE_ALLOWED_USER_IDS is not configured outside local development; rejecting fail-closed.',
        );
        throw new ForbiddenException('服务端尚未配置授权访问白名单，请联系应用所有者');
      }
      if (!this.warnedDevFallback) {
        this.warnedDevFallback = true;
        this.logger.warn(
          'BRIDGE_ALLOWED_USER_IDS is unset in local development mode; allowing local dev userContext.',
        );
      }
      return true;
    }

    if (!allowedIds.includes(userId)) {
      this.logger.warn(`Blocked unauthorized bridge access attempt by userId=${userId}`);
      throw new ForbiddenException('当前飞书账号不在授权遥控白名单内');
    }

    return true;
  }
}

/**
 * OpenAPI 路由纵深防御守卫：强制要求请求经妙搭 OpenAPI 网关以系统账号身份透传，
 * 阻断普通已登录用户会话（含免 CSRF 的 /openapi/* 跨站请求）直接调用桥接控制面。
 */
@Injectable()
export class BridgeSystemAccountGuard implements CanActivate {
  private readonly logger = new Logger(BridgeSystemAccountGuard.name);

  canActivate(context: ExecutionContext): boolean {
    const req = context.switchToHttp().getRequest<Request>();
    const rawFlag: unknown = req.userContext?.isSystemAccount;
    const isSystemFlag =
      rawFlag === true || rawFlag === 1 || rawFlag === 'true' || rawFlag === '1';
    const rawUserId: unknown = req.userContext?.userId;
    const userId = typeof rawUserId === 'string' ? rawUserId.trim() : '';

    // 妙搭 OpenAPI 网关校验 API Key 后注入系统身份：触发器/模拟网关携带 is_system_account=true/1，
    // 线上 OpenAPI 网关注入固定系统账号 userId="-1"；真实飞书登录用户（正整数 userId）与匿名请求一律拦截。
    if (isSystemFlag || userId === '-1') {
      return true;
    }
    this.logger.warn(
      `Blocked non-system-account access to OpenAPI route path=${req.path} userId=${userId || 'anon'} isSystemAccount=${String(rawFlag ?? 'undefined')}`,
    );
    throw new ForbiddenException('该开放接口仅允许授权 OpenAPI 系统账号访问');
  }
}
