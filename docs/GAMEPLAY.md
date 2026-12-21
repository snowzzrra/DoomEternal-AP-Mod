# Gameplay and options

Choose options under **CREATE PLAYER** before generation. During a session,
**VIEW ALL SETTINGS** shows the options chosen for your room.

On Linux, [install the room mod](INSTALL.md#on-linux-steam--proton) with the
launcher and set Steam's launch options to `WINEDLLOVERRIDES="msimg32=n,b" %command%`.
Keep the launcher open and start DOOM Eternal from Steam.

## Missions and victory

**Mission Pool** chooses eligible missions; **Mission Count** selects how many to play.
**Vanilla Order** uses their original order. **Random Mission Order** shuffles the
sequence. **Mission Access as Items** lets you enter a mission after finding its
Access item. Completed missions can be replayed from the Fortress of Doom.

Mission planning uses generated enemy composition, attributes and wave pressure.
Slayer's Path maps vanilla combat progression onto shuffled missions. Equipment preparation
and mandatory boss requirements contribute to difficulty; the configured goal stays last.

**Use DLC Content** controls DLC gear and enemy types separately from the mission
selection. Slayer Gate keys follow the missions and enabled gates, including DLC missions.
Choose your **Goal** and any **Additional Victory Requirements** before
generation. The launcher shows the tasks you still need during play.

**Skip Cutscenes** skips the openings of Hell on Earth, UAC Atlantica and The World Spear,
and the endings and credits of Final Sin and The Dark Lord. Samur's death scene always
plays in The Holt. With the option on, the game skips the DLC1 campaign credits.

**Campaign Difficulty** controls the game's difficulty. **Logic Difficulty** controls
the equipment Archipelago expects you to have before a fight. These are separate choices.
In Relaxed and Standard logic, missions from the second half of the seed expect a way to
get armor back: Flame Belch, or Super Shotgun with Meat Hook and Meat Hook Mastery.

**Ultra-Nightmare** plays on Nightmare with one difference from the game's own mode: a
death with no Extra Life and no Saving Throw left restarts the current mission (or Master
Level) from its beginning, not the whole campaign. Your inventory stays as it was at
death, and checks you already sent stay sent. Quitting, going back to the menu or a crash
continue from the last checkpoint as usual. A lethal DeathLink counts as a death.

## Master Levels

**Include Master Levels** adds the six standard Master Levels (Cultist Base, ARC Complex,
Taras Nabad, Super Gore Nest, Mars Core and World Spear). Each one has its own Access item,
can appear in any seed regardless of the Mission Pool, and keeps its original enemies
even with the Enemy Randomizer on. Kills in Master Levels count toward Killsanity during play.
Master Level checks are the Mission Complete, the large hidden pickups and, depending
on Arena Checks, each arena you clear.
The goal **Complete N Master Levels** asks for N different ones; the extra requirement
**Complete all Master Levels** asks for all of them.

## Checks

Besides the usual pickups, secrets and challenges:

- **Arena Checks** gives a check for each arena you clear: every campaign mission, DLC
  mission and Master Level, only DLC missions and Master Levels (default), only one of the
  two, or none. When a level brings you back to an arena with a new fight, that fight is
  a check of its own.
- In the DLC missions, Soulspheres, Mega Armors and BFG ammo pickups are checks.
- **Useful Fortress Rewards** sets how many of the Fortress battery room rewards hold a
  progression or useful item (75% by default). In a multiworld, the rest can hold filler
  or traps from other games, never your own.
- **Useful Slayer Gate Rewards** applies the same rule to included Slayer Gate completion
  rewards (75% by default), leaving their keys unchanged.

## Enemies

**Enemy Preset** supplies starting values for the Enemy Randomizer. Slayer's Path
offers a balanced campaign; Hell's Vanguard favors harder fights. Adjust weights,
attributes or special enemy limits to customize a preset.

**Enemy Count: Multiplier** scales the original count: 200% requests twice as many
enemies. **Auto** preserves at least the original count of each request and wave.
**Length** sets the total finite enemies across an arena. **Density** changes how
many can be alive together; **Intensity** changes the preference for stronger enemies.
Hell's Vanguard adds up to 20% finite enemies, with at most two superheavies alive
per arena. Icon of Wrath adds up to 30%, with up to three in large late arenas.
Limited and unlimited ammunition replacements keep their original quotas.
An arena never shrinks to a fraction of itself: if the fight it was matched with has
fewer than half the enemies the arena has in the original game, the arena uses its
own original size.
**Progressive Difficulty** raises the enemy mix gradually across whole missions,
with a smaller rise between waves. Mission Access as Items assigns missions
different difficulty steps and favors earlier Access rewards for easier options.

Health, damage, speed and size ranges use percentages: 100% is the usual value.
Equal minimum and maximum values fix an attribute. An individual enemy's setting
overrides the global range. Some scripted enemies and bosses keep their native behavior.
Automatic attributes start at 100%. Slayer's Path ends at up to 110% health,
105% damage and 105% speed; Hell's Vanguard at 125%, 115% and 110%; Icon of Wrath
at 135%, 120% and 110%. The two easier presets keep vanilla attributes.
Manually entered ranges take precedence.

**Special Enemy Limits** caps simultaneous randomized Marauders, Arch-viles,
Spirits, Buff Totems and Screechers. Totems and Screechers share the Arch-vile
limit and the combined special limit. Setting a weight to zero excludes that
species from random picks.

Secret Encounter timers scale with their randomized enemies and include 25%
extra time, with at least five extra seconds. **Easier Secret Encounters** adds
another 50%. Slayer Gate indicators show key ownership and
turn green after the server confirms completion.

## Kill rewards

**Killsanity** adds rewards at kill-counter targets. **Kills per Check: 100** gives
targets at 100, 200, 300 and so on. The counter includes observed deaths from traps,
respawns and mission replays. It records physical deaths rather than multiplying
a kill by the number of enemies it replaced.
The HUD displays the current total and next target below **Items Found**.

**Kill Rewards: Auto** excludes Master Levels from its campaign kill estimate. It adds
10% to the estimate, divides by Kills per Check and rounds down, up to 50 rewards.

A reward is in logic once the missions you can reach and complete add up to its
target: the sum of their kill estimates, plus 10% for the fights you repeat after
dying. Missions you can't reach yet don't count, so early in the seed only the first
targets are in logic.

A fixed reward count can go past what the campaign gives. Those extra rewards only
hold filler or traps, never progression or useful items, and count as reachable once
every mission is: reaching them means replaying missions.

The native death hook and recovery behavior have offline tests. Testing still needs
to confirm death coverage across enemy families and full campaigns in the game.

## Items, traps and recovery

**Trap Percentage** replaces extra filler rewards with selected traps. Empty
**Enabled Traps** uses helpful consumables instead. Received temporary effects
activate during safe gameplay; receiving another copy extends their duration.

**DeathLink** shares deaths with other enabled players. **Soft** allows Extra Lives
or Saving Throw to protect you. **Hardcore** causes death and checkpoint reload
without consuming those protections.
**Deaths before sending** in the launcher settings chooses how many of your deaths it
takes to send one DeathLink. Next to it, the launcher shows how many deaths are left
before the next one goes out. Changing the number starts the count again.

If an owned item appears missing, load a level and choose **RESYNC INVENTORY**.
Select the scope, return to DOOM and unpause within 30 seconds. The repair waits
for safe gameplay and cancels if you change room, save or level. It restores items
confirmed missing and leaves unknown ownership alone.

**Reveal AP Locations on Automap** helps locate AP pickups. Fast Travel becomes
available when replaying a completed mission.
