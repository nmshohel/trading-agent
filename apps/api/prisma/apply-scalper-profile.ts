/**
 * One-off: switch an EXISTING database to the multi-symbol SMC scalper profile.
 *
 *   pnpm db:scalper
 *
 * - Activates smc_scalper_v1 (the worker then ignores the legacy XAUUSD strategies)
 * - Applies 0.50% risk, 7 trades/day, 3 positions (1 per symbol), 2% daily / 5% weekly limits
 * - Enables DEMO auto-execute ONLY when no account is LIVE or LIVE-unlocked
 */
import "dotenv/config";
import { PrismaClient } from "@prisma/client";
import { SCALPER_RISK_PROFILE, SMC_SCALPER_PARAMETERS } from "./scalper-profile";

const prisma = new PrismaClient();

async function main() {
  const strategy = await prisma.strategy.upsert({
    where: { name_version: { name: "smc_scalper_v1", version: "1.0.0" } },
    update: { isActive: true, timeframe: "M3", parameters: SMC_SCALPER_PARAMETERS },
    create: {
      name: "smc_scalper_v1",
      version: "1.0.0",
      timeframe: "M3",
      isActive: true,
      parameters: SMC_SCALPER_PARAMETERS,
    },
  });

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
        strategyId: strategy.id,
        ...SCALPER_RISK_PROFILE,
        demoAutoExecute: allowAuto,
      },
    },
  });

  console.log(
    `SMC scalper profile applied. demoAutoExecute=${allowAuto}` +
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
