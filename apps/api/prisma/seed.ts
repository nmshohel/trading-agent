import "dotenv/config";
import bcrypt from "bcryptjs";
import { Prisma, PrismaClient, AiFallbackMode, UserRole } from "@prisma/client";
import { MULTI_SYMBOL_STRATEGIES } from "./scalper-profile";

const prisma = new PrismaClient();


async function main() {
  const ownerEmail = process.env.OWNER_EMAIL ?? "owner@local.dev";
  const ownerPassword =
    process.env.OWNER_PASSWORD ?? "ChangeMe123!StrongPassword";

  const passwordHash = await bcrypt.hash(ownerPassword, 12);

  const owner = await prisma.user.upsert({
    where: { email: ownerEmail },
    update: {},
    create: {
      email: ownerEmail,
      passwordHash,
      role: UserRole.OWNER,
      isActive: true,
    },
  });

  const existingSettings = await prisma.tradingSettings.findFirst();
  if (!existingSettings) {
    await prisma.tradingSettings.create({
      data: {
        symbol: process.env.MT5_SYMBOL ?? "XAUUSDc",
        riskPercent: "0.50",
        dailyLossLimit: "2.00",
        weeklyLossLimit: "5.00",
        maxPositions: 3,
        maxDailyTrades: 7,
        maxPendingProposals: 3,
        minRewardRisk: "2.00",
        maxSpread: "0.50",
        maxDeviationPoints: 30,
        commissionPerLot: "0.00",
        approvalExpirySeconds: 120,
        postRejectionCooldownMinutes: 15,
        rolloverBlackoutMinutes: 60,
        sessionWindows: {
          timezone: "UTC",
          rolloverStartUtc: "21:00",
          rolloverEndUtc: "22:00",
          allowedSessions: ["LONDON", "NEW_YORK"],
        },
        aiFallbackMode: AiFallbackMode.DETERMINISTIC_ONLY,
        isPaused: false,
        killSwitchActive: false,
      },
    });
  }

  for (const def of MULTI_SYMBOL_STRATEGIES) {
    await prisma.strategy.upsert({
      where: { name_version: { name: def.name, version: "1.0.0" } },
      update: {},
      create: {
        name: def.name,
        version: "1.0.0",
        timeframe: def.timeframe ?? "M3",
        isActive: def.isActive,
        parameters: def.parameters as Prisma.InputJsonValue,
      },
    });
  }

  await prisma.auditLog.create({
    data: {
      actorId: owner.id,
      action: "SYSTEM_SEED",
      entityType: "System",
      metadata: { seededAt: new Date().toISOString() },
    },
  });

  console.log(`Seed complete. Owner: ${owner.email}`);
}

main()
  .catch((err) => {
    console.error("Seed failed:", err);
    process.exit(1);
  })
  .finally(async () => {
    await prisma.$disconnect();
  });
