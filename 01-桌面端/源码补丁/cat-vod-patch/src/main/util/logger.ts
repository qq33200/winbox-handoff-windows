// src/main/util/logger.ts
// 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
// 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
import type { Logger } from '../../shared/types';
import { logsDir } from './paths';
import { appendFileSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';

mkdirSync(logsDir(), { recursive: true });
const logFile = join(logsDir(), `app-${new Date().toISOString().slice(0, 10)}.log`);

// stdout/stderr 是管道时，对端关闭后再 console.log 会抛 EPIPE，一次日志就能打崩主进程。
for (const stream of [process.stdout, process.stderr]) {
  try { stream?.on?.('error', () => undefined); } catch { /* 无流可挂 */ }
}

function stamp(level: string, t: string): string {
  return `${new Date().toISOString()} [${level}] ${t}`;
}
function emit(write: (line: string) => void, line: string): void {
  try { write(line); } catch { /* 管道已断开：文件日志已写 */ }
}

export const fileLogger: Logger = {
  i: (t) => { const s = stamp('I', t); try { appendFileSync(logFile, s + '\n'); } catch {} emit((l) => console.log(l), s); },
  w: (t) => { const s = stamp('W', t); try { appendFileSync(logFile, s + '\n'); } catch {} emit((l) => console.warn(l), s); },
  e: (t, err) => { const s = stamp('E', t + (err ? ' ' + (err instanceof Error ? err.message : String(err)) : '')); try { appendFileSync(logFile, s + '\n'); } catch {} emit((l) => console.error(l), s); },
};
