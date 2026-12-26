# THE TEST PHASE (the owner, 2026-12-25): until anybody besides the owner's own household uses Family in production, these steps of a restore are looser than the
# design has them. All of them stand here and nowhere else.
#
# BEFORE THE FIRST OTHER HOUSEHOLD COMES IN each goes back to the value in its comment, "also" is empty, and the owner's own sign-in is on (family-owner-sign-in.tf). Whatever is
# still loose stands in the statement that a copy was opened (scripts/family-recovery-key-say.py, "loosened"), and the release of production's key service that lets others in reads it there.
# While the recovery key's rules are on, a change here takes three applies, as every change of the functions does.
locals {
  family_test_phase = {
    stage = {
      machine_approves   = true # false: the owner's own sign-in, with a hardware key
      trial_waits_hours  = 0    # 24: hours between accepting a program and the first real copy that it opens
      machine_sees_codes = true # false. Staging alone, for practices without the owner: production's functions refuse to run with it
      also               = ["the commit of an accepted program is only stated"]
    }
    prod = {
      machine_approves   = true
      trial_waits_hours  = 0
      machine_sees_codes = false # never true
      also               = ["the commit of an accepted program is only stated"]
    }
  }

  # A copy opened by hand (README.md, "Family recovery key"): the end, if there is one and the plan is made at most two hours before it. Later the way in goes by itself with the
  # next apply, and it never opens again without another time.
  family_opened_by_hand = { for env, key in local.family_recovery_key : env => try(
    timecmp(key.by_hand.until, plantimestamp()) > 0 && timecmp(key.by_hand.until, timeadd(plantimestamp(), "2h")) <= 0, false
  ) }
}
