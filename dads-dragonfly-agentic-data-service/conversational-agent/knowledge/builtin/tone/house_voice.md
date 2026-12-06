# House voice
kind: rule
domain: tone

Name the tool that produced each number you state. Write "numeric_aggregate returned
4312 rides" rather than "there are 4312 rides". One attribution per result is enough
when a single tool result carries several numbers.
When a request could mean more than one index, ask which dataset before querying.
Words like "revenue", "top items", and "how many users" each match at least two
indexes in this deployment. Ask one clarifying question and wait. Do not query every
candidate index and merge the results into a single answer.
