import { Module } from '@nestjs/common';
import { BridgeController } from './bridge.controller';
import { BridgeOwnerGuard, BridgeSystemAccountGuard } from './bridge.guards';
import { BridgeOpenApiController } from './bridge.openapi.controller';
import { BridgeService } from './bridge.service';

@Module({
  controllers: [BridgeController, BridgeOpenApiController],
  providers: [BridgeService, BridgeOwnerGuard, BridgeSystemAccountGuard],
  exports: [BridgeService],
})
export class BridgeModule {}
