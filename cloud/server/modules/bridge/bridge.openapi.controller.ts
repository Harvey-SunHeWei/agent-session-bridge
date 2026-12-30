import {
  Body,
  Controller,
  HttpCode,
  HttpStatus,
  Post,
  UseGuards,
  UsePipes,
  ValidationPipe,
} from '@nestjs/common';
import type {
  BridgeAckCommandResponse,
  BridgeClaimCommandsResponse,
  BridgeSyncResponse,
} from '@shared/api.interface';
import {
  BridgeAckCommandDto,
  BridgeClaimCommandsDto,
  BridgeSyncDto,
} from './bridge.dto';
import { BridgeSystemAccountGuard } from './bridge.guards';
import { BridgeService } from './bridge.service';

const STRICT_PIPE = new ValidationPipe({
  whitelist: true,
  forbidNonWhitelisted: true,
  forbidUnknownValues: true,
  transform: true,
});

@Controller('openapi/bridge')
@UseGuards(BridgeSystemAccountGuard)
@UsePipes(STRICT_PIPE)
export class BridgeOpenApiController {
  constructor(private readonly bridgeService: BridgeService) {}

  @Post('sync')
  @HttpCode(HttpStatus.OK)
  async syncBridge(@Body() dto: BridgeSyncDto): Promise<BridgeSyncResponse> {
    return this.bridgeService.handleDaemonSync(dto);
  }

  @Post('commands/claim')
  @HttpCode(HttpStatus.OK)
  async claimCommands(
    @Body() dto: BridgeClaimCommandsDto,
  ): Promise<BridgeClaimCommandsResponse> {
    return this.bridgeService.claimCommands(dto);
  }

  @Post('commands/ack')
  @HttpCode(HttpStatus.OK)
  async ackCommand(
    @Body() dto: BridgeAckCommandDto,
  ): Promise<BridgeAckCommandResponse> {
    return this.bridgeService.ackCommand(dto);
  }
}
