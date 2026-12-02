# Fallback to regular Fargate after a Spot interruption or when Fargate Spot has no capacity, and the revert to
# Fargate Spot 60 minutes later.
# A service behind a load balancer also gets the old target re-registered (reregister_old_target is on by default).

provider "aws" {
  region = var.region
}

module "spot_interruption_handler" {
  source = "../.."

  cluster_arn  = var.cluster_arn
  service_name = var.service_name
}
