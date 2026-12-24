/**
 * One-off: switch an EXISTING database to the multi-symbol SMC scalper profile.
 *
 *   pnpm db:scalper
 *
 * - Upserts every strategy in MULTI_SYMBOL_STRATEGIES; only those marked isActive in
 *   scalper-profile.ts (currently Ema-20-Low-High only) are switched on. The worker then
 *   ignores the legacy XAUUSD strategies. Toggle any of them from the Settings page.
 * - Applies 0.50% risk, 10 trades/day, 3 positions (1 per symbol), 10% daily / 20% weekly limits
 * - Enables DEMO auto-execute ONLY when no account is LIVE or LIVE-unlocked
 */
import "dotenv/config";
import { Prisma, PrismaClient } from "@prisma/client";
import { MULTI_SYMBOL_STRATEGIES, SCALPER_RISK_PROFILE } from "./scalper-profile";

const prisma = new PrismaClient();

async function main() {
  const strategyIds: string[] = [];
  for (const def of MULTI_SYMBOL_STRATEGIES) {
    const row = await prisma.strategy.upsert({
      where: { name_version: { name: def.name, version: "1.0.0" } },
      update: {
        isActive: def.isActive,
        timeframe: def.timeframe ?? "M3",
        parameters: def.parameters as Prisma.InputJsonValue,
      },
      create: {
        name: def.name,
        version: "1.0.0",
        timeframe: def.timeframe ?? "M3",
        isActive: def.isActive,
        parameters: def.parameters as Prisma.InputJsonValue,
      },
    });
    strategyIds.push(row.id);
  }

  const liveAccount = await prisma.brokerAccount.findFirst({
    where: {
      isEnabled: true,
      OR: [{ mode: "LIVE" }, { liveUnlockedAt: { not: null } }],
    },
    select: { id: true },
  });
  const allowAuto = liveAccount === null;

  const settings = await prisma.tradingSettings.findFirst({
    orderBy: { updatedAt: "desc" },
  });
  if (!settings) {
    throw new Error("No TradingSettings row found — run `pnpm db:seed` first.");
  }
  await prisma.tradingSettings.update({
    where: { id: settings.id },
    data: { ...SCALPER_RISK_PROFILE, demoAutoExecute: allowAuto },
  });

  const owner = await prisma.user.findFirst({
    where: { role: "OWNER", isActive: true },
    select: { id: true },
  });
  await prisma.auditLog.create({
    data: {
      actorId: owner?.id ?? null,
      action: "SCALPER_PROFILE_APPLIED",
      entityType: "TradingSettings",
      entityId: settings.id,
      metadata: {
        strategyIds,
        ...SCALPER_RISK_PROFILE,
        demoAutoExecute: allowAuto,
      },
    },
  });

  console.log(
    `Multi-strategy profile applied (active: ${MULTI_SYMBOL_STRATEGIES.filter((s) => s.isActive)
      .map((s) => s.name)
      .join(", ")}). demoAutoExecute=${allowAuto}` +
      (allowAuto ? "" : " (LIVE account detected — auto-execute left OFF)"),
  );
}

main()
  .catch((err) => {
    console.error("Apply scalper profile failed:", err);
    process.exit(1);
  })
  .finally(async () => {
    await prisma.$disconnect();
  });
