variable "prefix" {
  description = "Short lowercase prefix for resource names."
  type        = string
  default     = "tfreview"
}

variable "location" {
  description = "Azure region."
  type        = string
  default     = "canadacentral"
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default = {
    project = "ai-terraform-pr-reviewer"
    env     = "demo"
  }
}
