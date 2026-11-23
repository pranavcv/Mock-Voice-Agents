// Run from a combat-ai-core checkout: npx ts-node -r tsconfig-paths/register -P tsconfig.json --transpile-only <this file> <itemId> <dataSourceId> <out.json>
// (copy it into the checkout first; it imports ./src/...). START_LISTENERS=false keeps the queues untouched.
// Calls the backend's real VoiceSimListenService (no HTTP auth) for one running item; writes the grant.
import { NestFactory } from '@nestjs/core';
import { writeFileSync } from 'fs';
import { AppModule } from './src/app.module';
import { VoiceSimListenService } from './src/voice-simulation/services/voice-sim-listen.service';

async function main(): Promise<void> {
  const [item, dataSourceId, out] = process.argv.slice(2);
  const app = await NestFactory.createApplicationContext(AppModule, { logger: ['error', 'warn'] });
  const t0 = Date.now();
  const grant = await app.get(VoiceSimListenService).listen(item, dataSourceId);
  writeFileSync(out, JSON.stringify(grant));
  console.log('grant in', Date.now() - t0, 'ms', { room: grant.room, identity: grant.identity, setupMs: grant.setupMs });
  await app.close();
  process.exit(0);
}
main().catch((e) => { console.error(e); process.exit(1); });
