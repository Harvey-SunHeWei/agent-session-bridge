import { Controller, Get, Render, Req } from '@nestjs/common';
import type { Request } from 'express';

function safeJsonForHtmlScript(value: unknown): string {
  return JSON.stringify(value ?? {})
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/&/g, '\\u0026')
    .replace(/'/g, '\\u0027')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
}

@Controller()
export class ViewController {
  @Get(['/', '*'])
  @Render('index')
  async render(@Req() req: Request): Promise<{ __platform__: string }> {
    const platformData = req.__platform_data__ ?? {};
    return {
      __platform__: safeJsonForHtmlScript(platformData),
    };
  }
}
