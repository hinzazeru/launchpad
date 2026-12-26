import { defineRailway, github, project, service } from "railway/iac";
// This repository manages only its own resources in the environment. Other
// repositories export their own partial name.
// See https://docs.railway.com/infrastructure-as-code#multi-repo-projects
export const partial = "launchpad";
export default defineRailway(() => {
  const launchpad = service("launchpad", {
    source: github("hinzazeru/launchpad", { branch: "main", checkSuites: false }),
    build: { builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    healthcheck: "/api/health",
    healthcheckTimeout: 120,
    replicas: { "us-west2": 1 },
  });

  return project("rail-linkedin-project", {
    variables: { managed: false },
    resources: [launchpad],
  });
});
