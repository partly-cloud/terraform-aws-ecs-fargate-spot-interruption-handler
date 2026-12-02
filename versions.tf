terraform {
  required_version = ">= 1.5.0"

  required_providers {
    # 5.27.0 added the python3.12 runtime and the state argument of aws_cloudwatch_event_rule
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.27"
    }
  }
}
