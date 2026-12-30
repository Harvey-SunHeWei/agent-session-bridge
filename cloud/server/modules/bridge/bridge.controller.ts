import {
  BadRequestException,
  Body,
  Controller,
  Get,
  Param,
  Post,
  UseGuards,
  UsePipes,
  ValidationPipe,
  type PipeTransform,
} from '@nestjs/common';
import { NeedLogin } from '@lark-apaas/fullstack-nestjs-core';
import {
  isValidSessionId,
  type BridgeOverviewResponse,
  type CommandEnqueuedResponse,
  type SessionDetailResponse,
  type UpdateSessionNotifyResponse,
} from '@shared/api.interface';
import {
  RespondInteractionDto,
  SendPromptDto,
  UpdateSessionNotifyDto,
} from './bridge.dto';
import { BridgeOwnerGuard } from './bridge.guards';
import { BridgeService } from './bridge.service';

const STRICT_PIPE = new ValidationPipe({
  whitelist: true,
  forbidNonWhitelisted: true,
  forbidUnknownValues: true,
  transform: true,
});

class ParseSessionIdPipe implements PipeTransform<string, string> {
  transform(value: string): string {
    if (typeof value !== 'string') {
      throw new BadRequestException('sessionId 格式不合法');
    }
    const trimmed = value.trim();
    if (!isValidSessionId(trimmed)) {
      throw new BadRequestException('sessionId 格式不合法');
    }
    return trimmed;
  }
}

const SESSION_ID_PIPE = new ParseSessionIdPipe();

@Controller('api/bridge')
@NeedLogin()
@UseGuards(BridgeOwnerGuard)
@UsePipes(STRICT_PIPE)
export class BridgeController {
  constructor(private readonly bridgeService: BridgeService) {}

  @Get('overview')
  async getOverview(): Promise<BridgeOverviewResponse> {
    return this.bridgeService.getOverview();
  }

  @Get('sessions/:sessionId')
  async getSessionDetail(
    @Param('sessionId', SESSION_ID_PIPE) sessionId: string,
  ): Promise<SessionDetailResponse> {
    return this.bridgeService.getSessionDetail(sessionId);
  }

  @Post('sessions/:sessionId/refresh')
  async refreshSession(
    @Param('sessionId', SESSION_ID_PIPE) sessionId: string,
  ): Promise<CommandEnqueuedResponse> {
    return this.bridgeService.requestRefreshSession(sessionId);
  }

  @Post('sessions/:sessionId/prompt')
  async sendPrompt(
    @Param('sessionId', SESSION_ID_PIPE) sessionId: string,
    @Body() dto: SendPromptDto,
  ): Promise<CommandEnqueuedResponse> {
    return this.bridgeService.enqueuePrompt(sessionId, dto);
  }

  @Post('sessions/:sessionId/cancel')
  async cancelTurn(
    @Param('sessionId', SESSION_ID_PIPE) sessionId: string,
  ): Promise<CommandEnqueuedResponse> {
    return this.bridgeService.enqueueCancel(sessionId);
  }

  @Post('sessions/:sessionId/respond')
  async respondInteraction(
    @Param('sessionId', SESSION_ID_PIPE) sessionId: string,
    @Body() dto: RespondInteractionDto,
  ): Promise<CommandEnqueuedResponse> {
    return this.bridgeService.enqueueInteractionResponse(sessionId, dto);
  }

  @Post('sessions/:sessionId/notify')
  async updateSessionNotify(
    @Param('sessionId', SESSION_ID_PIPE) sessionId: string,
    @Body() dto: UpdateSessionNotifyDto,
  ): Promise<UpdateSessionNotifyResponse> {
    return this.bridgeService.updateSessionNotify(sessionId, dto.notifyEnabled);
  }
}
