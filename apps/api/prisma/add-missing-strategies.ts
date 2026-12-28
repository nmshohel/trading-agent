/**
 * Create the strategies of scalper-profile.ts that the database does not have yet.
 *
 *   pnpm db:add-strategies
 *
 * New rows start switched OFF. Existing rows and the Trading Settings are not touched.
 */
import "dotenv/config";
import { Prisma, PrismaClient } from "@prisma/client";
import { MULTI_SYMBOL_STRATEGIES } from "./scalper-profile";

const prisma = new PrismaClient();

async function main() {
  for (const def of MULTI_SYMBOL_STRATEGIES) {
    const existing = await prisma.strategy.findFirst({ where: { name: def.name } });
    if (existing) {
      console.log(`${def.name}: exists (${existing.isActive ? "ON" : "OFF"}), unchanged`);
      continue;
    }
    await prisma.strategy.create({
      data: {
        name: def.name,
        version: "1.0.0",
        timeframe: def.timeframe ?? "M3",
        isActive: false,
        parameters: def.parameters as Prisma.InputJsonValue,
      },
    });
    console.log(`${def.name}: created, OFF`);
  }
}

main()
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  })
  .finally(() => prisma.$disconnect());
