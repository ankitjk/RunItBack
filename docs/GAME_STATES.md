# Game states - labelling definitions

The definitions of neutral and advantage, used when labelling the truth that
RunItBack's state detection is measured against (`tools/state_truth.py`). This
is the master copy: `label_format/schemas/game_state.json`, which the web
labeller reads, is generated from it. Keep the headings "Terms", "Rules" and
"Classes".

Drafted 2026-12-08 from the rule the project owner chose ("hit to recovery").
The owner set rules 2, 3 and 4 on 2026-12-11. The hit back in rule 3, and rules
5 and 6 (trades, the time after a knockout) are still a draft for the owner to
correct before or while labelling; a change here after games are labelled means
those games are checked again.

## Terms

- **Player 1** is the left HUD, **player 2** the right.
- **Back to even**: back on the stage (or a platform) and able to act, with
  the same or a similar number of options as the opponent. A player in
  hitstun, tumbling, knocked down, grabbed, in the air being juggled, offstage
  or on the ledge is not back to even.
- **Hit**: an attack or grab that connects and puts the other player in
  hitstun, a throw, tumble or knockdown. A hit on a shield is not a hit.

## Rules

1. Label from the frame the hit connects, not from when the damage number
   changes.
2. An advantage **starts** at a hit. Nothing else starts one: pressure on a
   shield, a player who jumped offstage by choice, or a missed tech with no
   hit before it are still `neutral`.
3. An advantage **ends** when the player who was hit is back to even: on the
   stage and able to act, with the same or a similar number of options as
   their opponent. Being able to act is not enough on its own: a player who
   can act but is still above the opponent, offstage or on the ledge has fewer
   options and is still at a disadvantage. It also ends the moment they hit
   back, and the label then goes straight to the other player's advantage.
4. The player in advantage does not need to keep landing hits. They can keep
   the opponent offstage, in a juggle or on the ledge, and it is still their
   advantage until the opponent is back to even, however long that takes.
5. A trade (both hit at once) is `neutral`, unless it leaves one player
   clearly unable to act while the other follows up; then it is that
   follow-up player's advantage from the trade.
6. A stock loss ends the advantage at the knockout. The time from the knockout
   until the respawned player comes off the platform is `neutral`.
7. Before GO!, after GAME!, and pauses are not labelled.

## Classes

**neutral** - Neither player is at a disadvantage: both have the same or a
similar number of options, and no hit has landed since both were last back to
even.

**p1_advantage** - Player 1 hit player 2, and player 2 is not yet back to even:
in hitstun, being juggled, offstage and recovering, on the ledge, knocked down
or grabbed.

**p2_advantage** - Player 2 hit player 1, and player 1 is not yet back to even:
in hitstun, being juggled, offstage and recovering, on the ledge, knocked down
or grabbed.
