# Fallback to regular Fargate after a Spot interruption, and the scheduled revert to Fargate Spot.
# A service behind a load balancer also gets the old target re-registered (reregister_old_target is on by default).

provider "aws" {
  region = var.region
}

module "spot_interruption_handler" {
  source = "../.."

  name         = "${var.service_name}-spot-interruption"
  cluster_arn  = var.cluster_arn
  service_name = var.service_name
}
