# Catalogue de marques

Marques de grande consommation et groupes auxquels elles sont liées, avec sources et dates de vérification.

C'est le catalogue lu par l'app Mon Boycott, sur iPhone et Android. Les apps installées vont le chercher ici : le nom du compte, du dépôt, de la branche et du fichier ne doivent pas changer.

Tout est dans `catalog.json` :

- `version` et `publishedOn` : numéro toujours croissant et date de publication ;
- `groups` : les groupes, chacun avec ses marques (`brands`) ;
- `source` et `verifiedOn` : la page qui établit le lien et la date à laquelle elle a été consultée ;
- `stakes` : les liens partiels, c'est-à-dire une participation, une coentreprise ou une licence.
- `aliases` : autres façons d'écrire un nom, reconnues comme la marque ;
- `aisle` : le rayon principal du groupe ;
- `nonFood` et `nonFoodNames` : noms valables aussi, ou seulement, pour l'hygiène, la beauté et l'entretien ;
- `format` : change seulement si les anciennes lectures du fichier ne peuvent plus le comprendre.

Les noms sont comparés sans tenir compte des majuscules, des accents ni de la ponctuation, et jamais par morceaux.

Les liens peuvent varier selon le pays et changer après une vente. Ce catalogue est indépendant et n'est affilié à aucune des marques ou entreprises citées.

## Signaler une erreur

Ouvrez une « issue » en indiquant la marque, la correction et un lien vers une page qui la prouve.

## Robot hebdomadaire

Chaque lundi, `robot/robot.py` compare le catalogue à Wikipédia, Wikidata et Open Food Facts. S'il trouve du nouveau, il ouvre une « issue » avec des pistes à vérifier. Il ne modifie jamais le catalogue : chaque changement est relu par une personne.

## Licence

Catalogue sous licence [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). Le texte complet est dans `LICENSE`.

Vous pouvez le réutiliser, à condition de citer « Catalogue de marques, Extreeeme » avec un lien vers ce dépôt, et de partager sous la même licence toute version modifiée rendue publique. Les noms de marques appartiennent à leurs propriétaires.
