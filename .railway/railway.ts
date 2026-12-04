import { defineRailway, github, postgres, preserve, project, service } from "railway/iac";

export default defineRailway(() => {
  const db = postgres("Postgres");
  const web = service("birthday-notifier", {
    source: github("andreiandronovich/birthday-notifier", { branch: "main" }),
    healthcheck: "/health",
    healthcheckTimeout: 60,
    replicas: 1,
    preDeploy: "python -m alembic upgrade head",
    env: {
      DATABASE_URL: db.env.DATABASE_URL,
      BOT_TOKEN: preserve(),
      SESSION_SECRET: preserve(),
      APP_BASE_URL: preserve(),
      ALLOWED_TELEGRAM_USER_IDS: preserve(),
      ADMIN_TELEGRAM_USER_IDS: preserve(),
      ALLOWED_CHAT_IDS: preserve(),
      DEFAULT_TIMEZONE: "Europe/Minsk",
      DEFAULT_REMINDER_TIME: "09:00",
      DEFAULT_CATCHUP_UNTIL: "21:00",
      OPENAI_API_KEY: preserve(),
    },
  });

  return project("birthday-notifier", { resources: [web, db] });
});
