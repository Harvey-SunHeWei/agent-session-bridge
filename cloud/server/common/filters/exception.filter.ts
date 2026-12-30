import { ExceptionFilter, Catch, ArgumentsHost, HttpException, HttpStatus } from '@nestjs/common';
import type { Response } from 'express';
import { BusinessException } from '../interfaces/exception.interface';
import { HTTP_STATUS_TO_RESPONSE_CODE_MAP, ResponseCode } from '../constants/api_response_code';
import { ApiErrorResponse } from '../interfaces/api_response.interface';

function extractHttpExceptionMessage(
  exceptionResponse: string | object,
  fallback: string,
): string {
  if (typeof exceptionResponse === 'string' && exceptionResponse.trim()) {
    return exceptionResponse;
  }
  if (typeof exceptionResponse === 'object' && exceptionResponse !== null) {
    const rawMsg = (exceptionResponse as { message?: unknown }).message;
    if (typeof rawMsg === 'string' && rawMsg.trim()) {
      return rawMsg;
    }
    if (Array.isArray(rawMsg)) {
      const first = rawMsg.find(
        (item: unknown) => typeof item === 'string' && item.trim().length > 0,
      );
      if (typeof first === 'string') {
        return first;
      }
    }
  }
  return fallback;
}

// 全局异常过滤器，用于捕获所有未处理的异常
@Catch()
export class GlobalExceptionFilter implements ExceptionFilter {
  catch(exception: unknown, host: ArgumentsHost) {
    const ctx = host.switchToHttp();
    const response = ctx.getResponse<Response>();

    // 如果响应头已发送，则不处理
    if (response.headersSent) {
      return;
    }

    const isDev = process.env.NODE_ENV === 'development';
    let errorResponse: Omit<ApiErrorResponse, 'httpStatus'>;
    let httpStatus: HttpStatus;

    if (exception instanceof BusinessException) {
      httpStatus = exception.httpStatus;
      errorResponse = {
        error: {
          code: exception.code,
          message: exception.message,
          details: exception.details,
          fieldErrors: exception.fieldErrors,
          timestamp: Date.now(),
        },
      };
    } else if (exception instanceof HttpException) {
      httpStatus = exception.getStatus() as HttpStatus;
      const exceptionResponse = exception.getResponse();

      errorResponse = {
        error: {
          code: HTTP_STATUS_TO_RESPONSE_CODE_MAP[httpStatus],
          message: extractHttpExceptionMessage(exceptionResponse, exception.message),
          details:
            isDev && typeof exceptionResponse === 'object'
              ? JSON.stringify(exceptionResponse)
              : undefined,
          timestamp: Date.now(),
        },
      };
    } else if (
      typeof exception === 'object' &&
      exception !== null &&
      (exception as { code?: unknown }).code === '22P02'
    ) {
      httpStatus = HttpStatus.NOT_FOUND;
      errorResponse = {
        error: {
          code: ResponseCode.NOT_FOUND,
          message: '资源不存在',
          timestamp: Date.now(),
        },
      };
    } else {
      httpStatus = HttpStatus.INTERNAL_SERVER_ERROR;
      const cause = (exception as Error).cause;
      errorResponse = {
        error: {
          code: ResponseCode.INTERNAL_ERROR,
          message: '服务器内部错误',
          ...(isDev
            ? {
                stack: (exception as Error).stack,
                cause:
                  cause instanceof Error
                    ? { ...cause, message: cause.message }
                    : cause,
              }
            : {}),
          timestamp: Date.now(),
        },
      };
    }

    response.status(httpStatus).json(errorResponse);
  }
}
