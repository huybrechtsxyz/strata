# A real plan for the plan review's redaction test (docs/work/ai-output-review.md, P3).
#
# Built-in `terraform_data` only: no provider to download, no cloud. regenerate.ps1 applies it once with
# generation = 1, then plans generation = 2, so the recorded plan holds a replace, a destroy, an update and creates.
# The planted secret (`db_password`) sits in a sensitive variable, in a sensitive attribute, in an unmarked
# attribute and in a for_each key: the four places a value reaches a plan.

variable "db_password" {
  type      = string
  sensitive = true
}

variable "generation" {
  type = number
}

variable "keep_old" {
  type = bool
}

# Replaced: `triggers_replace` changes. Its input holds the secret through a sensitive variable.
resource "terraform_data" "database" {
  input            = { sku = "GP${var.generation}", password = var.db_password }
  triggers_replace = var.generation
}

# Updated in place: only `input` changes. The secret is unmarked here.
resource "terraform_data" "settings" {
  input = { generation = var.generation, connection = "Server=db;Password=${nonsensitive(var.db_password)}" }
}

# Destroyed: removed from the configuration's count.
resource "terraform_data" "old" {
  count = var.keep_old ? 1 : 0
  input = "legacy"
}

# Created, one with the secret as its for_each key: a name built from a value.
resource "terraform_data" "keyed" {
  for_each = var.generation > 1 ? toset(["plain", nonsensitive(var.db_password)]) : toset([])
  input    = each.key
}
